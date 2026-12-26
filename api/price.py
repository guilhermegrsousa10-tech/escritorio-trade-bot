#!/usr/bin/env python3
"""Preço público: GET /api/price?symbols=ETHUSDT,BTCUSDT.

Só leitura pública da Binance Futuros (ticker price), sem secrets,
sem endpoint assinado e incapaz de operar. Serve para o Muse no
chat atualizar o Guilherme sobre operações abertas.

Proteção anti-abuso: no máximo 5 símbolos validados por regex,
cache em memória de 30s por conjunto de símbolos (inclusive para
erro) e sem retry em 418/429/451.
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

MAX_SYMBOLS = 5
SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,20}USDT$")
CACHE_TTL_SECONDS = 30
CLIENT_TIMEOUT_SECONDS = 5

_cache_lock = threading.Lock()
_cache: dict[tuple[str, ...], dict[str, Any]] = {}


def parse_symbols(raw: Optional[str]) -> tuple[list[str], Optional[str]]:
    """Valida a query; devolve (símbolos, erro). Sem chamar a Binance."""
    if raw is None or not raw.strip():
        return [], "Informe ?symbols=ETHUSDT,BTCUSDT (máx. 5)."
    parts = [p.strip().upper() for p in raw.split(",") if p.strip()]
    if not parts:
        return [], "Informe ?symbols=ETHUSDT,BTCUSDT (máx. 5)."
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


def _default_fetch(symbols: list[str]) -> dict[str, str]:
    # Sem credenciais de propósito: leitura pública, incapaz de operar.
    # Uma única chamada para todos os símbolos pedidos.
    client = bot.BinanceClient(timeout=CLIENT_TIMEOUT_SECONDS)
    data = client.public_get(
        "/fapi/v1/ticker/price",
        {"symbols": json.dumps(symbols, separators=(",", ":"))})
    prices: dict[str, str] = {}
    rows = data if isinstance(data, list) else [data]
    for row in rows:
        if isinstance(row, dict) and row.get("symbol") in symbols:
            prices[str(row["symbol"])] = str(row.get("price"))
    return prices


def _error_payload(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, bot.BinanceError) and exc.status in (418, 429, 451):
        payload: dict[str, Any] = {
            "ok": False,
            "outcome": f"binance_http_{exc.status}",
            "status_http": exc.status,
            "trading_enabled": False,
            "prices": {},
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
                "prices": {}}
    return {"ok": False, "outcome": f"network_error_{type(exc).__name__}",
            "trading_enabled": False, "prices": {}}


def run_price_endpoint(
    raw_symbols: Optional[str],
    fetch_fn: Callable[[list[str]], dict[str, str]] = _default_fetch,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    cache: Optional[dict[tuple[str, ...], dict[str, Any]]] = None,
) -> tuple[int, dict[str, Any]]:
    """GET público com cache de 30s/instância (inclusive p/ erro)."""
    symbols, error = parse_symbols(raw_symbols)
    if error:
        return 400, {"ok": False, "outcome": "invalid_symbols",
                     "trading_enabled": False, "prices": {},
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
        try:
            prices = fetch_fn(symbols)
            payload = {
                "ok": True,
                "outcome": "ok",
                "trading_enabled": False,
                "market": "futures",
                "generated_at": datetime.fromtimestamp(
                    wall_clock(), tz=timezone.utc).isoformat(),
                "prices": {s: prices.get(s) for s in symbols},
            }
        except Exception as exc:  # BinanceError ou rede: sem retry
            payload = _error_payload(exc)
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
                         "public, max-age=15, s-maxage=30")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        query = parse_qs(urlparse(self.path).query)
        raw = query.get("symbols", [None])[0]
        status, payload = run_price_endpoint(raw)
        self._send_json(status, payload)

    def do_POST(self) -> None:  # noqa: N802
        self._send_json(405, {"ok": False, "outcome": "method_not_allowed",
                              "trading_enabled": False, "prices": {}})

    def log_message(self, format: str, *args: Any) -> None:
        pass
