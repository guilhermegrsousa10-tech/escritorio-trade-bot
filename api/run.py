#!/usr/bin/env python3
"""Execução como Vercel Function: POST /api/run (cron de 5 min).

SÓ opera se TRADING_ENABLED for exatamente "true" E os secrets da
Binance estiverem no ambiente. Caso contrário responde
trading_enabled:false sem chamar a Binance e sem nenhuma ordem.

Com trading ligado, cada invocação reconstrói o estado da Binance
(stateless, nada guardado entre chamadas):
1. saldo/posições/ordens/modo + resultado realizado do dia
   (REALIZED_PNL + COMMISSION + FUNDING_FEE, dia no fuso de SP);
2. recusa se Hedge Mode, se já houver posição/ordem (1 por vez) ou
   se a trava diária de -0,50 USDT foi atingida;
3. scan público enxuto (12 candidatos + BTC/ETH, derivativos nos 6
   primeiros, threads) e só entra com score >= 72 (BTC/ETH >= 82);
4. reconfere posição/ordens logo antes de entrar;
5. margem isolada, dimensionamento pelas travas do bot.py (risco
   0,10 USDT comum / 0,25 BTC-ETH, margem máx. 2,50 USDT e metade
   do saldo, alavancagem só a necessária), entrada a mercado com
   clientOrderId determinístico por janela de 5 min, stop+alvo via
   Algo Order reduceOnly; se a proteção falhar, fecha na hora e
   confirma pela conta (outcome urgente se não confirmar).

429/418/451: outcome claro, sem retry interno. Como é stateless, o
prazo do ban não persiste entre invocações: durante um ban, desligar
o workflow (Disable workflow) até o banned_until passar.

Limitações honestas: duas invocações simultâneas fora do cron
poderiam enxergar a conta vazia ao mesmo tempo (o cron do GitHub usa
concurrency para não sobrepor); o resultado do dia não inclui PnL
não realizado de posição aberta (posição aberta já bloqueia entrada
nova); entre execuções quem protege é só o stop/alvo na Binance.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot  # noqa: E402
from _common import (  # noqa: E402
    PostOnlyHandler, account_summary, binance_error_payload, env,
    make_client, token_gate,
)

DEEP_LIMIT = 12
DERIVATIVES_LIMIT = 6
MAX_WORKERS = 8


def _default_scan(client: Any) -> tuple[list[Any], list[str], dict[str, Any]]:
    return bot.scan_market_with_rules(
        client, deep_limit=DEEP_LIMIT,
        derivatives_limit=DERIVATIVES_LIMIT, max_workers=MAX_WORKERS)


def _run_summary(summary: dict[str, Any]) -> dict[str, Any]:
    """Resumo p/ log do cron (público): sem saldo/PnL detalhado."""
    return {
        "position_mode": summary["position_mode"],
        "positions_open": len(summary["positions"]),
        "open_orders": len(summary["open_orders"]),
        "open_algo_orders": len(summary["open_algo_orders"]),
        "daily_loss_lock": summary["daily_loss_lock"],
    }


def _blocked(summary: dict[str, Any]) -> Optional[str]:
    """Outcome de bloqueio a partir do estado, ou None se livre."""
    if summary["position_mode"] == "hedge":
        return "hedge_mode_refused"
    state = summary["_state"]
    if state["positions"] or state["open_orders"] or state["open_algo_orders"]:
        return "already_open"
    if summary["daily_loss_lock"]:
        return "daily_loss_lock"
    return None


def run_trade_endpoint(
    provided_token: str,
    expected_token: str,
    trading_enabled_raw: str,
    api_key: str,
    private_key_pem: str,
    client_factory: Callable[[str, str], Any] = make_client,
    scan_fn: Callable[[Any], tuple[list[Any], list[str], dict[str, Any]]]
    = _default_scan,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[int, dict[str, Any]]:
    """Lógica do endpoint, separada do handler para teste com mock."""
    gate = token_gate(provided_token, expected_token, False)
    if gate is not None:
        return gate
    if trading_enabled_raw != "true":
        # Desligado: nem chama a Binance, nenhuma ordem.
        return 200, {"ok": True, "outcome": "trading_disabled",
                     "trading_enabled": False,
                     "message": "Trading desligado: nenhuma ordem foi "
                                "enviada. Para ligar, TRADING_ENABLED=true "
                                "na Vercel + redeploy."}
    if not (api_key.strip() and private_key_pem.strip()):
        return 503, {"ok": False,
                     "outcome": "binance_secrets_not_configured",
                     "trading_enabled": False,
                     "message": "TRADING_ENABLED=true mas faltam "
                                "BINANCE_API_KEY/BINANCE_PRIVATE_KEY na "
                                "Vercel. Nenhuma ordem foi enviada."}
    started = clock()
    try:
        client = client_factory(api_key, private_key_pem)
        client.sync_time()
        summary = account_summary(client)
        blocked = _blocked(summary)
        if blocked:
            return 200, {"ok": True, "outcome": blocked,
                         "trading_enabled": True,
                         "duration_seconds": round(clock() - started, 2),
                         **_run_summary(summary)}
        opportunities, notes, rules_by_symbol = scan_fn(client)
        eligible = [opp for opp in opportunities
                    if opp.score >= bot.score_min_for(opp.symbol)]
        if not eligible:
            best = opportunities[0] if opportunities else None
            return 200, {"ok": True, "outcome": "no_opportunity",
                         "trading_enabled": True,
                         "duration_seconds": round(clock() - started, 2),
                         "best": ({"symbol": best.symbol, "side": best.side,
                                   "score": best.score,
                                   "score_min": bot.score_min_for(best.symbol)}
                                  if best else None),
                         "notes": notes[:4],
                         **_run_summary(summary)}
        # Reconfere a conta logo antes de entrar (o scan levou segundos).
        summary = account_summary(client)
        blocked = _blocked(summary)
        if blocked:
            return 200, {"ok": True, "outcome": blocked,
                         "trading_enabled": True,
                         "duration_seconds": round(clock() - started, 2),
                         **_run_summary(summary)}
        available = summary["_state"]["available"]
        attempts: list[dict[str, Any]] = []
        for opp in eligible:
            rules = rules_by_symbol.get(opp.symbol)
            if rules is None:
                attempts.append({"symbol": opp.symbol,
                                 "outcome": "rules_unavailable"})
                continue
            result = bot.execute_opportunity(client, opp, rules, available)
            attempts.append(result)
            if result["outcome"] == "sizing_rejected":
                continue  # tenta o próximo candidato elegível
            return 200, {"ok": result["outcome"] in (
                             "opened_protected", "protection_failed_closed"),
                         "outcome": result["outcome"],
                         "trading_enabled": True,
                         "duration_seconds": round(clock() - started, 2),
                         "attempts": attempts,
                         "notes": notes[:4]}
        return 200, {"ok": True, "outcome": "all_candidates_rejected",
                     "trading_enabled": True,
                     "duration_seconds": round(clock() - started, 2),
                     "attempts": attempts, "notes": notes[:4]}
    except Exception as exc:
        return 200, binance_error_payload(exc, True, clock() - started)


class handler(PostOnlyHandler):  # noqa: N801 (nome exigido pela Vercel)
    def endpoint(self, provided_token: str) -> tuple[int, dict[str, Any]]:
        return run_trade_endpoint(
            provided_token,
            env("RUN_TOKEN"),
            env("TRADING_ENABLED"),
            env("BINANCE_API_KEY"),
            env("BINANCE_PRIVATE_KEY"),
        )
