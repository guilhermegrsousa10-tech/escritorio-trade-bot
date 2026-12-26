#!/usr/bin/env python3
"""Health check da Vercel Function: GET /api/health -> {"status": "ok"}.

Não chama a Binance e não expõe nenhum dado. Serve para confirmar que
o deploy subiu antes do teste único em /api/binance_test.
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler
from typing import Any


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

    def do_GET(self) -> None:  # noqa: N802
        self._send_json(200, {"status": "ok"})

    def do_POST(self) -> None:  # noqa: N802
        self._send_json(405, {"error": "method_not_allowed"})

    def log_message(self, format: str, *args: Any) -> None:
        pass
