#!/usr/bin/env python3
"""Scan público completo como Vercel Function: POST /api/scan.

Contexto: o teste único Vercel (sin1) -> Binance retornou HTTP 200 em
2026-12-25, então o scanner completo foi adaptado para este executor.

Segurança (esta etapa é SÓ análise):
- Exige header X-Run-Token igual à variável RUN_TOKEN (503 sem a
  variável, 401 com token errado/ausente) — nesses casos a Binance
  nem é chamada.
- Cliente Binance SEM credenciais: nenhuma chave é lida do ambiente,
  nenhum endpoint assinado é chamado e NENHUMA ordem pode sair daqui,
  mesmo se TRADING_ENABLED mudar. Trading fica fora desta etapa.
- Resposta redigida: top candidatos (símbolo, score, direção, motivos
  resumidos), recusas contadas, duração. Nunca saldo, secret, IP,
  headers ou corpo de erro da Binance.

Tempo/peso (IP compartilhado, limite Binance 2400 peso/min por IP):
scan enxuto para a Vercel — triagem de todos os perpétuos USDT,
análise profunda nos 12 melhores (+ BTC/ETH sempre), derivativos só
nos 6 primeiros, chamadas públicas em paralelo (8 threads) e timeout
de 5s por chamada. Estimativa: ~64 requisições e ~160 de peso por
scan (snapshot ~56 + klines ~84 + derivativos ~18), bem abaixo de
300/scan. maxDuration de 60s no vercel.json é só teto de segurança
(Hobby permite até 300s com Fluid compute); a meta é terminar em
poucos segundos.

Stateless: nada é guardado entre invocações. Em 429/418 a resposta
traz outcome claro com retry_after_seconds/banned_until quando a
Binance informa, sem retry interno. Backoff persistente entre
chamadas ainda é limitação conhecida (próxima etapa pode usar um
armazenamento externo gratuito); até lá, quem chama não deve repetir
em loop durante o ban.
"""
from __future__ import annotations

import hmac
import json
import os
import sys
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, Optional

# bot.py fica na raiz do repositório; a função roda a partir de api/.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot  # noqa: E402

DEEP_LIMIT = 12
DERIVATIVES_LIMIT = 6
MAX_WORKERS = 8
CLIENT_TIMEOUT_SECONDS = 5
TOP_CANDIDATES = 5


def _default_scan() -> tuple[list[Any], list[str]]:
    # Sem credenciais de propósito: scan público, incapaz de operar.
    client = bot.BinanceClient(timeout=CLIENT_TIMEOUT_SECONDS)
    return bot.scan_market(
        client,
        deep_limit=DEEP_LIMIT,
        derivatives_limit=DERIVATIVES_LIMIT,
        max_workers=MAX_WORKERS,
    )


def _summarize(opportunities: list[Any], notes: list[str],
               duration: float) -> dict[str, Any]:
    top = []
    for opp in opportunities[:TOP_CANDIDATES]:
        top.append({
            "symbol": opp.symbol,
            "side": opp.side,
            "score": opp.score,
            "score_min": bot.score_min_for(opp.symbol),
            "reasons": list(opp.reasons)[:3],
            "rejections": list(opp.rejections)[:3],
        })
    # Recusas/penalidades contadas por tipo (sem expor valores de conta).
    rejection_counts: Counter[str] = Counter()
    for opp in opportunities:
        for rejection in opp.rejections:
            # Agrupa removendo o detalhe numérico entre parênteses.
            kind = rejection.split(" (")[0].strip()
            rejection_counts[kind] += 1
    best = opportunities[0] if opportunities else None
    return {
        "ok": True,
        "outcome": "ok",
        "trading_enabled": False,
        "duration_seconds": round(duration, 2),
        "candidates_analyzed": len(opportunities),
        "best": ({"symbol": best.symbol, "side": best.side,
                  "score": best.score,
                  "score_min": bot.score_min_for(best.symbol)}
                 if best else None),
        "top": top,
        "rejections_counted": dict(rejection_counts.most_common()),
        "notes": notes[:4],
    }


def run_scan_endpoint(
    provided_token: str,
    expected_token: str,
    scan_fn: Callable[[], tuple[list[Any], list[str]]] = _default_scan,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[int, dict[str, Any]]:
    """Lógica do endpoint, separada do handler para teste com mock."""
    if not expected_token:
        return 503, {"ok": False, "outcome": "run_token_not_configured",
                     "trading_enabled": False}
    if not hmac.compare_digest((provided_token or "").encode(),
                               expected_token.encode()):
        return 401, {"ok": False, "outcome": "unauthorized",
                     "trading_enabled": False}
    started = clock()
    try:
        opportunities, notes = scan_fn()
    except bot.BinanceError as exc:
        duration = round(clock() - started, 2)
        if exc.status in (418, 429, 451):
            payload: dict[str, Any] = {
                "ok": False,
                "outcome": f"binance_http_{exc.status}",
                "status_http": exc.status,
                "trading_enabled": False,
                "duration_seconds": duration,
            }
            if exc.retry_after_seconds is not None:
                payload["retry_after_seconds"] = exc.retry_after_seconds
            if exc.banned_until:
                payload["banned_until"] = exc.banned_until
            return 200, payload
        return 200, {"ok": False, "outcome": "binance_error",
                     "status_http": exc.status,
                     "trading_enabled": False,
                     "duration_seconds": duration}
    except Exception as exc:  # rede/timeout inesperado: sem detalhe interno
        return 200, {"ok": False,
                     "outcome": f"network_error_{type(exc).__name__}",
                     "trading_enabled": False,
                     "duration_seconds": round(clock() - started, 2)}
    return 200, _summarize(opportunities, notes, clock() - started)


class handler(BaseHTTPRequestHandler):  # noqa: N801 (nome exigido pela Vercel)
    server_version = "escritorio-trade-bot/1.0"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if 0 < length <= 65536:
            self.rfile.read(length)
        status, payload = run_scan_endpoint(
            self.headers.get("X-Run-Token", ""),
            os.environ.get("RUN_TOKEN", ""),
        )
        self._send_json(status, payload)

    def do_GET(self) -> None:  # noqa: N802
        # POST de propósito: crawler/robô de busca não dispara scan.
        self._send_json(405, {"ok": False, "outcome": "method_not_allowed",
                              "trading_enabled": False})

    def log_message(self, format: str, *args: Any) -> None:
        pass  # nunca logar headers (o token vai em header)
