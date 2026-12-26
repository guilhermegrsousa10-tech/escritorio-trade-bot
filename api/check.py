#!/usr/bin/env python3
"""Check somente leitura como Vercel Function: POST /api/check.

Primeiro uso da chave API, ainda SEM operar:
- Exige X-Run-Token igual a RUN_TOKEN (503 sem a variável, 401 com
  token errado) — nesses casos a Binance nem é chamada.
- Lê BINANCE_API_KEY/BINANCE_PRIVATE_KEY do ambiente da Vercel.
  Sem os dois: 503 outcome binance_secrets_not_configured, sem ecoar
  valor nenhum e sem chamar a Binance.
- Só leitura assinada: saldo Futuros USDT, posições abertas, modo
  de posição (one-way/hedge), ordens abertas e condicionais
  (stop/alvo), resultado realizado do dia e trava diária.
  NENHUMA ordem é enviada daqui, com trading ligado ou não.
- Resposta é para o dono do robô (saldo aparece). Nunca chave,
  assinatura, IP ou corpo cru de erro. Atenção: se chamar pelo
  workflow do GitHub em repositório público, o log fica público —
  não compartilhar print com saldo se não quiser expor.
- 429/418/451: outcome claro com retry_after/banned_until quando
  informado, sem retry interno.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import (  # noqa: E402
    PostOnlyHandler, account_summary, binance_error_payload, env,
    make_client, public_account_summary, token_gate,
)


def run_check_endpoint(
    provided_token: str,
    expected_token: str,
    api_key: str,
    private_key_pem: str,
    trading_enabled: bool = False,
    client_factory: Callable[[str, str], Any] = make_client,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[int, dict[str, Any]]:
    """Lógica do endpoint, separada do handler para teste com mock."""
    gate = token_gate(provided_token, expected_token, trading_enabled)
    if gate is not None:
        return gate
    if not (api_key.strip() and private_key_pem.strip()):
        return 503, {"ok": False,
                     "outcome": "binance_secrets_not_configured",
                     "trading_enabled": trading_enabled,
                     "message": "Cadastrar BINANCE_API_KEY e "
                                "BINANCE_PRIVATE_KEY na Vercel e fazer "
                                "redeploy. Nenhuma consulta foi feita."}
    started = clock()
    try:
        client = client_factory(api_key, private_key_pem)
        client.sync_time()
        summary = account_summary(client)
    except Exception as exc:
        return 200, binance_error_payload(exc, trading_enabled,
                                          clock() - started)
    payload = public_account_summary(summary)
    payload.update({
        "ok": True,
        "outcome": "ok",
        "trading_enabled": trading_enabled,
        "duration_seconds": round(clock() - started, 2),
        "message": "Check somente leitura: nenhuma ordem foi enviada.",
    })
    return 200, payload


class handler(PostOnlyHandler):  # noqa: N801 (nome exigido pela Vercel)
    def endpoint(self, provided_token: str) -> tuple[int, dict[str, Any]]:
        return run_check_endpoint(
            provided_token,
            env("RUN_TOKEN"),
            env("BINANCE_API_KEY"),
            env("BINANCE_PRIVATE_KEY"),
            trading_enabled=env("TRADING_ENABLED") == "true",
        )
