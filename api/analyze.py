#!/usr/bin/env python3
"""Análise a fundo sob demanda: GET /api/analyze?symbols=SOLUSDT,XRPUSDT.

Guilherme pede as criptos famosas e o Muse consulta aqui: roda a
mesma análise profunda do scanner (multi-TF 15m/1h/4h, score 0-100
explicável, motivos, penalidades/rejeições, funding e derivativos,
regime BTC/ETH) só nos símbolos pedidos, em Futuros perpétuo USDT.

Só leitura pública: nenhuma chave/secret é lida, nenhum endpoint
assinado é chamado e nenhuma ordem pode sair daqui. Não é sinal:
score alto aqui não vira recomendação automática (o sinal manual
continua sendo o /api/signal, com corte e dimensionamento).

Proteção anti-abuso: máx. 10 símbolos validados por regex, cache em
memória de 4 minutos por conjunto de símbolos (inclusive para erro
418/429/451), lock contra chamadas simultâneas e sem retry.
"""
from __future__ import annotations

import copy
import json
import re
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot  # noqa: E402

MAX_SYMBOLS = 10
SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,20}USDT$")
CACHE_TTL_SECONDS = 240          # 4 minutos por instância/conjunto
CLIENT_TIMEOUT_SECONDS = 5
MAX_WORKERS = 8

# Mesmos cortes de rejeição dura do sinal manual (api/signal.py),
# para o Muse explicar por que um score alto ainda não é sinal.
MAX_STRETCHED_ATR = 2.5
RSI_LONG_MAX = 78.0
RSI_SHORT_MIN = 22.0
MAX_ABS_FUNDING = 0.0010         # 0,10%
MAX_ATR_PCT_1H = 0.045

_cache_lock = threading.Lock()
_cache: dict[tuple[str, ...], dict[str, Any]] = {}


def parse_symbols(raw: Optional[str]) -> tuple[list[str], Optional[str]]:
    """Valida a query; devolve (símbolos, erro). Sem chamar a Binance."""
    if raw is None or not raw.strip():
        return [], "Informe ?symbols=SOLUSDT,XRPUSDT (máx. 10)."
    parts = [p.strip().upper() for p in raw.split(",") if p.strip()]
    if not parts:
        return [], "Informe ?symbols=SOLUSDT,XRPUSDT (máx. 10)."
    if len(parts) > MAX_SYMBOLS:
        return [], f"Máximo de {MAX_SYMBOLS} símbolos por chamada."
    invalid = [p for p in parts if not SYMBOL_RE.match(p)]
    if invalid:
        return [], ("Símbolo inválido (formato esperado: letras/números "
                    "terminando em USDT).")
    seen: list[str] = []
    for p in parts:
        if p not in seen:
            seen.append(p)
    return seen, None


def _default_analyze(symbols: list[str]):
    # Sem credenciais de propósito: análise pública, incapaz de operar.
    client = bot.BinanceClient(timeout=CLIENT_TIMEOUT_SECONDS)
    return bot.analyze_symbols(client, symbols, max_workers=MAX_WORKERS)


def score_min_signal(symbol: str) -> float:
    # Mesmo corte do sinal manual (api/signal.py): BTC/ETH 78
    # desde a calibração de 2026-12-25; comum 75.
    if symbol in {"BTCUSDT", "ETHUSDT"}:
        return 78.0
    return 75.0


def hard_rejections(opp: Any) -> list[str]:
    out: list[str] = []
    stretched = float(getattr(opp, "stretched_atr", 0.0) or 0.0)
    if stretched > MAX_STRETCHED_ATR:
        out.append(f"esticado da média ({stretched:.1f} ATR > 2,5)")
    rsi_1h = float(getattr(opp, "rsi_1h", 50.0) or 50.0)
    if opp.side == "LONG" and rsi_1h > RSI_LONG_MAX:
        out.append(f"RSI 1h extremo para compra ({rsi_1h:.0f} > 78)")
    if opp.side == "SHORT" and rsi_1h < RSI_SHORT_MIN:
        out.append(f"RSI 1h extremo para venda ({rsi_1h:.0f} < 22)")
    if abs(float(opp.funding_rate or 0.0)) > MAX_ABS_FUNDING:
        out.append(f"funding extremo ({opp.funding_rate * 100:+.3f}%)")
    atr_pct = float(getattr(opp, "atr_pct_1h", 0.0) or 0.0)
    if atr_pct > MAX_ATR_PCT_1H or any(
            "volatilidade anormal" in r for r in opp.rejections):
        out.append("volatilidade anormal no 1h")
    if getattr(opp, "timeframe_conflict", False) or any(
            "timeframes em conflito" in r for r in opp.rejections):
        out.append("timeframes em conflito")
    return out


def _summary(opp: Any) -> dict[str, Any]:
    return {
        "symbol": opp.symbol,
        "market": getattr(opp, "market", "futures"),
        "side": opp.side,
        "score": opp.score,
        "score_min_signal": score_min_signal(opp.symbol),
        "current_price": bot.fmt_decimal(opp.price),
        "departments": dict(getattr(opp, "departments", {}) or {}),
        "reasons": list(opp.reasons),
        "rejections": list(opp.rejections),
        "hard_rejections": hard_rejections(opp),
        "funding_rate_pct": round(float(opp.funding_rate or 0.0) * 100, 4),
        "rsi_1h": float(getattr(opp, "rsi_1h", 50.0) or 50.0),
        "atr_pct_1h": round(float(getattr(opp, "atr_pct_1h", 0.0) or 0.0) * 100, 3),
        "stretched_atr": float(getattr(opp, "stretched_atr", 0.0) or 0.0),
        "timeframe_conflict": bool(getattr(opp, "timeframe_conflict", False)),
        "quote_volume_24h_usdt": round(float(opp.quote_volume_24h or 0.0), 2),
        "spread_pct": round(float(opp.spread_pct or 0.0) * 100, 4),
    }


def _error_payload(exc: Exception, duration: float) -> dict[str, Any]:
    if isinstance(exc, bot.BinanceError) and exc.status in (418, 429, 451):
        payload: dict[str, Any] = {
            "ok": False,
            "outcome": f"binance_http_{exc.status}",
            "status_http": exc.status,
            "trading_enabled": False,
            "results": [],
            "duration_seconds": round(duration, 2),
            "reason": ("IP temporariamente banido/limitado pela Binance; "
                       "não repetir em loop."
                       if exc.status in (418, 429) else
                       "Localização do servidor restrita pela Binance."),
        }
        if exc.retry_after_seconds is not None:
            payload["retry_after_seconds"] = exc.retry_after_seconds
        if exc.banned_until:
            payload["banned_until"] = exc.banned_until
        return payload
    if isinstance(exc, bot.BinanceError):
        return {"ok": False, "outcome": "binance_error",
                "status_http": exc.status, "trading_enabled": False,
                "results": [], "duration_seconds": round(duration, 2)}
    return {"ok": False, "outcome": f"network_error_{type(exc).__name__}",
            "trading_enabled": False, "results": [],
            "duration_seconds": round(duration, 2)}


def run_analyze_endpoint(
    raw_symbols: Optional[str],
    analyze_fn: Callable[[list[str]], Any] = _default_analyze,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    cache: Optional[dict[tuple[str, ...], dict[str, Any]]] = None,
) -> tuple[int, dict[str, Any]]:
    """GET público com cache de 4 min/instância (inclusive p/ erro)."""
    symbols, error = parse_symbols(raw_symbols)
    if error:
        return 400, {"ok": False, "outcome": "invalid_symbols",
                     "trading_enabled": False, "results": [],
                     "reason": error}
    store = _cache if cache is None else cache
    key = tuple(symbols)
    with _cache_lock:
        now = clock()
        entry = store.get(key)
        if entry is not None:
            age = now - entry["stored_at"]
            if age < CACHE_TTL_SECONDS:
                payload = copy.deepcopy(entry["payload"])
                payload["cached"] = True
                payload["cache_age_seconds"] = round(age, 1)
                return 200, payload
        started = clock()
        try:
            opportunities, notes, counts = analyze_fn(symbols)
            by_symbol = {o.symbol: o for o in opportunities}
            results = []
            for symbol in symbols:  # ordem pedida
                opp = by_symbol.get(symbol)
                if opp is None:
                    results.append({"symbol": symbol, "market": "futures",
                                    "error": "sem análise (ver notes)"})
                else:
                    results.append(_summary(opp))
            payload = {
                "ok": True,
                "outcome": "ok",
                "trading_enabled": False,
                "market": "futures",
                "generated_at": datetime.fromtimestamp(
                    wall_clock(), tz=timezone.utc).isoformat(timespec="seconds"),
                "duration_seconds": round(clock() - started, 2),
                "counts": counts,
                "notes": notes[:12],
                "results": results,
            }
        except Exception as exc:  # BinanceError ou rede: sem retry
            payload = _error_payload(exc, clock() - started)
        payload["cached"] = False
        payload["cache_age_seconds"] = 0.0
        store[key] = {"stored_at": clock(),
                      "payload": copy.deepcopy(payload)}
        return 200, payload


class handler(BaseHTTPRequestHandler):  # noqa: N801 (nome exigido pela Vercel)
    server_version = "escritorio-trade-bot/1.0"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control",
                         "public, max-age=60, s-maxage=240")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        query = parse_qs(urlparse(self.path).query)
        raw = query.get("symbols", [None])[0]
        status, payload = run_analyze_endpoint(raw)
        self._send_json(status, payload)

    def do_POST(self) -> None:  # noqa: N802
        self._send_json(405, {"ok": False, "outcome": "method_not_allowed",
                              "trading_enabled": False, "results": []})

    def log_message(self, format: str, *args: Any) -> None:
        pass
