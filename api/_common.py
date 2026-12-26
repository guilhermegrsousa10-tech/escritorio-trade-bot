#!/usr/bin/env python3
"""Helpers compartilhados das Vercel Functions com chave (check/run).

Arquivo com "_" na frente: a Vercel não cria rota para ele, é só
módulo interno. Segurança:
- Token X-Run-Token comparado com hmac.compare_digest.
- Erros da Binance viram outcome claro SEM corpo cru, sem mensagem
  original, sem chave/assinatura/IP. Só status HTTP, código Binance
  e uma dica genérica por categoria.
- 429/418/451: outcome próprio com retry_after/banned_until quando
  a Binance informa. Nenhum retry é feito aqui.
"""
from __future__ import annotations

import hmac
import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot  # noqa: E402

CLIENT_TIMEOUT_SECONDS = 10

# Dicas genéricas por código Binance (sem ecoar a mensagem original).
_CODE_HINTS = {
    -2015: "chave API inválida, sem permissão ou IP não autorizado",
    -2014: "formato da chave API inválido",
    -1022: "assinatura inválida (chave privada não bate com a pública)",
    -1021: "relógio fora de sincronia com a Binance",
    -2019: "margem insuficiente",
    -2027: "alavancagem acima do permitido para o saldo/símbolo",
    -4061: "modo de posição incompatível (conferir One-way/Hedge)",
    -4046: "margem já está no tipo pedido",
    -2010: "ordem rejeitada pela Binance",
    -1013: "filtro do símbolo violado (quantidade/preço/notional)",
    -1003: "limite de pedidos atingido",
}


def token_gate(provided_token: str, expected_token: str,
               trading_enabled: bool = False
               ) -> Optional[tuple[int, dict[str, Any]]]:
    """None se o token está certo; senão (status, payload) pronto."""
    if not expected_token:
        return 503, {"ok": False, "outcome": "run_token_not_configured",
                     "trading_enabled": trading_enabled}
    if not hmac.compare_digest((provided_token or "").encode(),
                               expected_token.encode()):
        return 401, {"ok": False, "outcome": "unauthorized",
                     "trading_enabled": trading_enabled}
    return None


def binance_error_payload(exc: Exception, trading_enabled: bool,
                          duration: float) -> dict[str, Any]:
    """Erro redigido: nunca corpo cru/mensagem/chave/assinatura/IP."""
    if isinstance(exc, bot.BinanceError):
        if exc.status in (418, 429, 451):
            payload: dict[str, Any] = {
                "ok": False,
                "outcome": f"binance_http_{exc.status}",
                "status_http": exc.status,
                "trading_enabled": trading_enabled,
                "duration_seconds": round(duration, 2),
                "message": ("IP temporariamente banido/limitado pela "
                            "Binance; não repetir em loop."
                            if exc.status in (418, 429) else
                            "Localização do servidor restrita pela Binance."),
            }
            if exc.retry_after_seconds is not None:
                payload["retry_after_seconds"] = exc.retry_after_seconds
            if exc.banned_until:
                payload["banned_until"] = exc.banned_until
            return payload
        hint = _CODE_HINTS.get(exc.code or 0)
        payload = {
            "ok": False,
            "outcome": "binance_error",
            "status_http": exc.status,
            "binance_code": exc.code,
            "trading_enabled": trading_enabled,
            "duration_seconds": round(duration, 2),
        }
        if hint:
            payload["message"] = hint
        return payload
    return {"ok": False,
            "outcome": f"network_error_{type(exc).__name__}",
            "trading_enabled": trading_enabled,
            "duration_seconds": round(duration, 2)}


def make_client(api_key: str, private_key_pem: str) -> bot.BinanceClient:
    return bot.BinanceClient(api_key=api_key,
                             private_key_pem=private_key_pem,
                             timeout=CLIENT_TIMEOUT_SECONDS)


def _num(value: Any) -> float:
    return float(bot.dec(value))


def summarize_positions(positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for pos in positions:
        amount = bot.dec(pos.get("positionAmt"))
        out.append({
            "symbol": pos.get("symbol"),
            "side": "LONG" if amount > 0 else "SHORT",
            "quantity": bot.fmt_decimal(abs(amount)),
            "entry_price": _num(pos.get("entryPrice")),
            "mark_price": _num(pos.get("markPrice")),
            "unrealized_pnl_usdt": round(_num(pos.get("unRealizedProfit")), 4),
            "leverage": pos.get("leverage"),
            "margin_type": pos.get("marginType"),
            "liquidation_price": _num(pos.get("liquidationPrice")),
        })
    return out


def summarize_orders(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Sem orderId/clientOrderId: resumo basta para o dono conferir.
    return [{
        "symbol": order.get("symbol"),
        "side": order.get("side"),
        "type": order.get("type") or order.get("orderType"),
        "quantity": order.get("origQty") or order.get("quantity"),
        "price": order.get("price"),
        "reduce_only": order.get("reduceOnly"),
    } for order in orders]


def summarize_algo_orders(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{
        "symbol": order.get("symbol"),
        "side": order.get("side"),
        "type": order.get("orderType") or order.get("type"),
        "quantity": order.get("quantity"),
        "trigger_price": order.get("triggerPrice"),
        "reduce_only": order.get("reduceOnly"),
    } for order in orders]


def account_summary(client: Any) -> dict[str, Any]:
    """Estado reconstruído da Binance (stateless): saldo/posições/ordens."""
    state = bot.account_state(client)
    realized = bot.realized_today(client)
    return {
        "balance_usdt": float(state["balance"]),
        "available_usdt": float(state["available"]),
        "positions": summarize_positions(state["positions"]),
        "open_orders": summarize_orders(state["open_orders"]),
        "open_algo_orders": summarize_algo_orders(state["open_algo_orders"]),
        "position_mode": "hedge" if bot.hedge_mode_enabled(client) else "one_way",
        "realized_today_usdt": round(float(realized), 4),
        "daily_loss_lock": bot.daily_loss_exceeded(realized),
        "_state": state,
        "_realized": realized,
    }


def public_account_summary(summary: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in summary.items() if not k.startswith("_")}


class PostOnlyHandler(BaseHTTPRequestHandler):
    """Handler POST com token; subclasses definem endpoint()."""

    server_version = "escritorio-trade-bot/1.0"

    def endpoint(self, provided_token: str) -> tuple[int, dict[str, Any]]:
        raise NotImplementedError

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
        status, payload = self.endpoint(self.headers.get("X-Run-Token", ""))
        self._send_json(status, payload)

    def do_GET(self) -> None:  # noqa: N802
        # POST de propósito: crawler/robô de busca não dispara nada.
        self._send_json(405, {"ok": False, "outcome": "method_not_allowed",
                              "trading_enabled": False})

    def log_message(self, format: str, *args: Any) -> None:
        pass  # nunca logar headers (token/chave vão em header)


def env(name: str) -> str:
    return os.environ.get(name, "")
