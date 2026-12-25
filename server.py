#!/usr/bin/env python3
"""Servidor HTTP mínimo (só stdlib) para rodar o scan no Render.

Desenho: o GitHub Actions acorda este serviço a cada 5 minutos com
POST /run + header X-Run-Token. O scan roda em thread única; /health e
/status nunca expõem saldo, secrets ou IDs de ordens.

Trading continua desligado, salvo TRADING_ENABLED exatamente "true"
(mesma regra do bot.py). Sem RUN_TOKEN configurado, /run fica fechado.
"""
from __future__ import annotations

import hmac
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

import bot


def _iso(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat(timespec="seconds")


def _now_iso() -> str:
    return _iso(time.time())


def default_scan() -> int:
    """Executa um scan reutilizando a estratégia do bot.py."""
    client = bot.BinanceClient(
        api_key=os.environ.get("BINANCE_API_KEY", ""),
        private_key_pem=os.environ.get("BINANCE_PRIVATE_KEY", ""),
    )
    trading_enabled = os.environ.get("TRADING_ENABLED", "false") == "true"
    return bot.run_scan(client, trading_enabled)


class ScanRunner:
    """Garante no máximo um scan por vez e guarda um resumo redigido."""

    def __init__(self, scan_fn: Callable[[], int] = default_scan,
                 clock: Callable[[], float] = time.time):
        self._scan_fn = scan_fn
        self._clock = clock
        self._run_lock = threading.Lock()
        self._state_lock = threading.Lock()
        # Backoff 429/418 só em memória: reinício/deploy do Render zera.
        # Enquanto ativo, /run é recusado sem chamar a Binance.
        self._backoff_until_epoch: Optional[float] = None
        self._state: dict[str, Any] = {
            "state": "idle",
            "last_started_at": None,
            "last_finished_at": None,
            "last_result": None,
            "backoff_until": None,
            "retry_after_seconds": None,
        }

    def _backoff_remaining(self) -> Optional[int]:
        if self._backoff_until_epoch is None:
            return None
        remaining = int(self._backoff_until_epoch - self._clock())
        return remaining if remaining > 0 else None

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            snapshot = json.loads(json.dumps(self._state))
            remaining = self._backoff_remaining()
            if remaining is None:
                snapshot["backoff_until"] = None
                snapshot["retry_after_seconds"] = None
                if snapshot["state"] == "backoff":
                    snapshot["state"] = "idle"
            else:
                snapshot["backoff_until"] = _iso(self._backoff_until_epoch)
                snapshot["retry_after_seconds"] = remaining
                if snapshot["state"] != "running":
                    snapshot["state"] = "backoff"
            return snapshot

    def try_start(self) -> tuple[bool, Optional[str], Optional[int]]:
        """Inicia o scan em thread.

        Retorna (iniciou, motivo_recusa, retry_after_seconds). Motivos:
        "already_running" ou "binance_backoff" (429/418 ainda ativo).
        """
        with self._state_lock:
            remaining = self._backoff_remaining()
            if remaining is not None:
                return False, "binance_backoff", remaining
        if not self._run_lock.acquire(blocking=False):
            return False, "already_running", None
        # Reconfere após pegar o lock (outro scan pode ter acabado de
        # registrar um backoff entre a checagem e o lock).
        with self._state_lock:
            remaining = self._backoff_remaining()
        if remaining is not None:
            self._run_lock.release()
            return False, "binance_backoff", remaining
        thread = threading.Thread(target=self._run, name="scan", daemon=True)
        thread.start()
        return True, None, None

    def _run(self) -> None:
        started = time.monotonic()
        with self._state_lock:
            self._state["state"] = "running"
            self._state["last_started_at"] = _iso(self._clock())
        outcome = "ok"
        ok = True
        retry_after: Optional[int] = None
        banned_until: Optional[str] = None
        try:
            code = self._scan_fn()
            if code != 0:
                ok = False
                outcome = f"exit_code_{code}"
        except bot.BinanceError as exc:
            ok = False
            outcome = f"binance_http_{exc.status}" if exc.status else "binance_error"
            if exc.status in (429, 418):
                retry_after = exc.retry_after_seconds or bot.DEFAULT_BACKOFF_SECONDS[exc.status]
                banned_until = exc.banned_until or _iso(self._clock() + retry_after)
        except Exception as exc:  # nunca vaza mensagem/secret no status
            ok = False
            outcome = f"error_{type(exc).__name__}"
        finally:
            duration = round(time.monotonic() - started, 1)
            with self._state_lock:
                if retry_after:
                    self._backoff_until_epoch = self._clock() + retry_after
                    self._state["state"] = "backoff"
                    self._state["backoff_until"] = _iso(self._backoff_until_epoch)
                    self._state["retry_after_seconds"] = retry_after
                else:
                    self._state["state"] = "idle"
                self._state["last_finished_at"] = _iso(self._clock())
                result: dict[str, Any] = {
                    "ok": ok,
                    "outcome": outcome,
                    "duration_seconds": duration,
                }
                if retry_after:
                    result["retry_after_seconds"] = retry_after
                    result["banned_until"] = banned_until
                self._state["last_result"] = result
            extra = (f" retry_after_seconds={retry_after} banned_until={banned_until}"
                     if retry_after else "")
            print(f"scan finished ok={ok} outcome={outcome} duration={duration}s{extra}",
                  file=sys.stderr, flush=True)
            self._run_lock.release()


def make_handler(runner: ScanRunner,
                 token_getter: Callable[[], str] = lambda: os.environ.get("RUN_TOKEN", "")):
    class Handler(BaseHTTPRequestHandler):
        server_version = "escritorio-trade-bot/1.0"

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 (nome exigido pela stdlib)
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send_json(200, {"status": "ok"})
            elif path == "/status":
                self._send_json(200, runner.status())
            else:
                self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != "/run":
                self._send_json(404, {"error": "not_found"})
                return
            expected = token_getter() or ""
            if not expected:
                self._send_json(503, {"error": "run_token_not_configured"})
                return
            provided = self.headers.get("X-Run-Token", "")
            if not hmac.compare_digest(provided.encode(), expected.encode()):
                self._send_json(401, {"error": "unauthorized"})
                return
            started, reason, retry_after = runner.try_start()
            if started:
                self._send_json(202, {"status": "started"})
            elif reason == "binance_backoff":
                status = runner.status()
                self._send_json(429, {
                    "error": "binance_backoff",
                    "retry_after_seconds": retry_after,
                    "banned_until": status.get("backoff_until"),
                })
            else:
                self._send_json(409, {"error": "already_running"})

        def log_message(self, format: str, *args: Any) -> None:
            # Só método/caminho/status; nunca headers (o token vai em header).
            sys.stderr.write("%s %s\n" % (self.command, self.path.split("?", 1)[0]))

    return Handler


def main() -> int:
    port = int(os.environ.get("PORT", "10000"))
    runner = ScanRunner()
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(runner))
    print(f"Servidor ouvindo em 0.0.0.0:{port} | Trading: "
          f"{'LIGADO' if os.environ.get('TRADING_ENABLED') == 'true' else 'DESLIGADO'}",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
