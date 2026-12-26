#!/usr/bin/env python3
"""Teste único de conectividade Vercel (sin1) -> Binance Futures.

Faz EXATAMENTE UMA requisição pública GET /fapi/v1/time, sem retry,
sem chave API e sem ordem. Serve só para descobrir se o IP de saída
compartilhado da Vercel em Singapore recebe 200, 418, 451 ou 403 da
Binance antes de comprometer o robô com esse executor.

Proteção: POST com header X-Run-Token igual à variável RUN_TOKEN
(mesmo valor do Render/GitHub). Sem RUN_TOKEN no ambiente: 503.
Token errado/ausente: 401. A resposta é redigida: nunca ecoa IP,
headers, token nem o corpo de erro da Binance (que pode conter IP).

Padrão Vercel: arquivo em api/ com classe `handler` herdando de
BaseHTTPRequestHandler vira uma Vercel Function em /api/binance_test
(doc oficial: /docs/functions/runtimes/python/api-directory).
"""
from __future__ import annotations

import hmac
import json
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable, Optional

BINANCE_TIME_URL = "https://fapi.binance.com/fapi/v1/time"
TIMEOUT_SECONDS = 5


def fetch_binance_time() -> tuple[int, Optional[int]]:
    """Uma única requisição pública à Binance. Sem retry.

    Retorna (status_http, server_time_ms ou None). Em erro HTTP da
    Binance, devolve só o código — o corpo do erro nunca é lido nem
    repassado (pode conter o IP de saída).
    """
    request = urllib.request.Request(
        BINANCE_TIME_URL,
        method="GET",
        headers={"User-Agent": "escritorio-trade-bot-test/1.0",
                 "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as resp:
            status = int(resp.status)
            server_time: Optional[int] = None
            if status == 200:
                try:
                    payload = json.loads(resp.read(4096).decode("utf-8", "replace"))
                    value = payload.get("serverTime")
                    if isinstance(value, int):
                        server_time = value
                except (ValueError, AttributeError):
                    server_time = None
            return status, server_time
    except urllib.error.HTTPError as exc:
        # 418/451/403 etc.: só o código, sem ler o corpo.
        return int(exc.code), None


def run_binance_test(provided_token: str, expected_token: str,
                     fetch_fn: Callable[[], tuple[int, Optional[int]]] = fetch_binance_time
                     ) -> tuple[int, dict[str, Any]]:
    """Lógica do teste, separada do handler para ser testável com mock."""
    if not expected_token:
        return 503, {"ok": False, "outcome": "run_token_not_configured"}
    if not hmac.compare_digest((provided_token or "").encode(),
                               expected_token.encode()):
        return 401, {"ok": False, "outcome": "unauthorized"}
    try:
        status_http, server_time = fetch_fn()  # exatamente uma chamada
    except Exception as exc:  # rede/DNS/timeout: sem detalhe sensível
        return 200, {"ok": False, "status_http": None,
                     "outcome": f"network_error_{type(exc).__name__}"}
    payload: dict[str, Any] = {
        "ok": status_http == 200,
        "status_http": status_http,
        "outcome": "ok" if status_http == 200 else f"binance_http_{status_http}",
    }
    if status_http == 200 and server_time is not None:
        payload["server_time"] = server_time
    return 200, payload


class handler(BaseHTTPRequestHandler):  # noqa: N801 (nome exigido pela Vercel)
    server_version = "escritorio-trade-bot/1.0"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        # Drena um corpo pequeno, se vier, para não travar a conexão.
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if 0 < length <= 65536:
            self.rfile.read(length)
        status, payload = run_binance_test(
            self.headers.get("X-Run-Token", ""),
            os.environ.get("RUN_TOKEN", ""),
        )
        self._send_json(status, payload)

    def do_GET(self) -> None:  # noqa: N802
        # POST de propósito: crawler/robô de busca não dispara o teste.
        self._send_json(405, {"ok": False, "outcome": "method_not_allowed"})

    def log_message(self, format: str, *args: Any) -> None:
        pass  # nunca logar headers (o token vai em header)
