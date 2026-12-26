#!/usr/bin/env python3
"""Sinal manual público: GET /api/signal.

Contexto: a Binance bloqueou ativar Futuros na chave API pela região
da conta, então o robô NÃO opera. Este endpoint só ANALISA e devolve
um sinal pronto para o Guilherme executar manualmente no app, se ele
decidir. Nenhuma chave/secret é lida, nenhum endpoint assinado é
chamado e nenhuma ordem pode sair daqui.

Por que GET público sem token: quem consulta é o Muse no chat, que
não conhece o RUN_TOKEN. Proteção anti-abuso:
- Cache em memória de 4 minutos por instância: chamadas repetidas
  devolvem o mesmo resultado (cached: true + idade), sem chamar a
  Binance de novo. Vale também para erro (418/429/451), para não
  martelar a Binance durante ban de IP compartilhado.
- Lock: invocações simultâneas na mesma instância esperam o scan em
  andamento em vez de disparar vários.
- Sem retry interno em nenhum erro.

Mercado revisado: SOMENTE Futuros — todos os contratos perpétuos
USDT da Binance (LONG e SHORT), que é o que o Guilherme consegue
operar com USDT. Nada de Spot. O JSON traz market: "futures" e
counts com quantos contratos foram triados. A watchlist das
famosas (SOL, XRP, BNB, DOGE, ADA, LINK, AVAX, DOT, LTC, NEAR)
entra sempre na análise profunda, além de BTC/ETH e dos melhores
da triagem — atenção especial é só analisar a fundo toda vez, o
critério de sinal não muda para elas. Sem retry em 418/429/451.

Critério do sinal (mais duro que o do robô automático, porque quem
executa é humano, com atraso):
- Score >= 75 (BTC/ETH >= 78; calibração de 2026-12-25 mostrou
  que o corte 82 era raro demais e não se pagava).
- Sem rejeição dura: esticado > 2,5 ATR da média (calibração:
  perseguir ativo esticado/score altíssimo foi o pior bucket), RSI 1h extremo
  (> 78 comprando / < 22 vendendo), funding extremo
  (|funding| > 0,10%), volatilidade anormal no 1h (ATR > 4,5%) ou
  timeframes em conflito.
- Dimensionamento com banca informada em ?bankroll=NUMERO (padrão
  5 USDT; Guilherme atualiza todo dia) e risco de 1% por sinal
  (ex.: banca 5,21 => risco 0,0521 USDT, incluindo estimativa de
  taxas/slippage), margem
  isolada, alavancagem <= 5x comum, ETH <= 10x, BTC <= 20x só para
  atingir o notional mínimo, 1 posição por vez. O teto de 0,05
  NUNCA é furado: se o notional mínimo do símbolo impedir risco tão
  baixo (caso típico de BTC/ETH), o candidato é recusado e, sem
  outro elegível, signal vem null com o motivo.
- Alvo a 4R (RR 1:4, escolhido por Guilherme em 2026-12-25):
  take profit = 4x a distância do stop, antes
  do arredondamento de tick.

signal_id determinístico (símbolo+lado+janela de 15 min UTC) para o
Muse deduplicar e não mandar o mesmo sinal duas vezes no chat.
"""
from __future__ import annotations

import copy
import json
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot  # noqa: E402

DEEP_LIMIT = 12
DERIVATIVES_LIMIT = 6
MAX_WORKERS = 8
CLIENT_TIMEOUT_SECONDS = 5

CACHE_TTL_SECONDS = 240          # 4 minutos por instância
SIGNAL_SCORE_MIN = 75.0          # comum
MAJOR_SIGNAL_SCORE_MIN = 78.0    # BTC/ETH no sinal manual (era 82;
                                 # robô automático mantém bot.MAJOR_SCORE_MIN)
ENTRY_VALID_MINUTES = 10
BANKROLL = bot.TEST_BANKROLL     # padrão 5 USDT sem ?bankroll=
BANKROLL_MIN = Decimal("1")
BANKROLL_MAX = Decimal("100000")
RISK_PCT = 1                     # 1% da banca por sinal
TAKE_PROFIT_R = Decimal("4")     # RR 1:4 (escolha de Guilherme, 2026-12-25)
# Taxas estimadas ida+volta (taker 0,05% x2). O risco total
# (stop + taxas) nunca passa de 1% da banca informada: com banca
# de 5 USDT, contrato comum com notional mínimo de 5 USDT e stop
# de até ~0,9% cabe (5 x (0,9%+0,1%) = 0,05); stop maior estoura
# o teto e o sinal vem null, sem aumentar o risco escondido.
# Banca maior eleva o teto proporcionalmente (e pode viabilizar
# BTC/ETH); margem máxima = 50% da banca e notional comum máximo
# = 2x a banca (mínimo de 10, como no preset de 5 USDT).
FEE_RATE_ROUND_TRIP = Decimal("0.0010")

# Rejeições duras (sinal manual não sai com nenhuma destas).
MAX_STRETCHED_ATR = 2.5
RSI_LONG_MAX = 78.0
RSI_SHORT_MIN = 22.0
MAX_ABS_FUNDING = 0.0010         # 0,10%
MAX_ATR_PCT_1H = 0.045           # volatilidade anormal (mesmo corte do bot)

_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"entries": {}}


def _default_scan() -> tuple[list[Any], list[str], dict[str, Any], dict[str, Any]]:
    # Sem credenciais de propósito: análise pública, incapaz de operar.
    # Só Futuros perpétuo USDT (todos os contratos).
    client = bot.BinanceClient(timeout=CLIENT_TIMEOUT_SECONDS)
    return bot.scan_futures_with_counts(
        client,
        deep_limit=DEEP_LIMIT,
        derivatives_limit=DERIVATIVES_LIMIT,
        max_workers=MAX_WORKERS,
    )


def score_min_signal(symbol: str) -> float:
    if symbol in {"BTCUSDT", "ETHUSDT"}:
        return MAJOR_SIGNAL_SCORE_MIN
    return SIGNAL_SCORE_MIN


def parse_bankroll(raw: Optional[str]) -> Decimal:
    """?bankroll=5.21 (aceita vírgula). Ausente => padrão 5 USDT.

    Inválido/fora de 1..100000 levanta ValueError (handler devolve
    400 sem chamar a Binance).
    """
    if raw is None or raw == "":
        return BANKROLL
    text = raw.strip().replace(",", ".")
    try:
        value = Decimal(text)
    except Exception as exc:
        raise ValueError(f"bankroll inválido: {raw!r}") from exc
    if not value.is_finite() or value < BANKROLL_MIN or value > BANKROLL_MAX:
        raise ValueError(
            f"bankroll fora do intervalo {BANKROLL_MIN}..{BANKROLL_MAX}: {raw!r}")
    return value


def _stretched_atr(opp: Any) -> float:
    value = float(getattr(opp, "stretched_atr", 0.0) or 0.0)
    if value:
        return value
    # Fallback: oportunidades antigas/mocks só com texto de rejeição.
    for rejection in opp.rejections:
        match = re.search(r"esticado da média \(([\d.]+) ATR", rejection)
        if match:
            return float(match.group(1))
    return 0.0


def hard_rejections(opp: Any) -> list[str]:
    """Motivos duros para NÃO mandar sinal, mesmo com score alto."""
    out: list[str] = []
    stretched = _stretched_atr(opp)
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


def _best_summary(opp: Optional[Any]) -> Optional[dict[str, Any]]:
    if opp is None:
        return None
    return {
        "symbol": opp.symbol,
        "market": getattr(opp, "market", "futures"),
        "side": opp.side,
        "score": opp.score,
        "score_min_signal": score_min_signal(opp.symbol),
        "current_price": bot.fmt_decimal(opp.price),
        "reasons": list(opp.reasons)[:3],
        "rejections": list(opp.rejections)[:3],
        "hard_rejections": hard_rejections(opp),
    }


def _signal_id(symbol: str, side: str, now_epoch: float) -> str:
    window = int(now_epoch // 900) * 900  # janela de 15 minutos UTC
    stamp = datetime.fromtimestamp(window, tz=timezone.utc).strftime("%Y%m%d%H%M")
    return f"{symbol}-{side}-{stamp}"


def build_signal_payload(
    opportunities: list[Any],
    notes: list[str],
    rules_by_symbol: dict[str, Any],
    now_epoch: float,
    duration: float,
    counts: Optional[dict[str, Any]] = None,
    bankroll: Decimal = BANKROLL,
) -> dict[str, Any]:
    """Decide o sinal a partir do scan. Função pura p/ teste com mock."""
    generated = datetime.fromtimestamp(now_epoch, tz=timezone.utc)
    risk_cap = bankroll * Decimal(RISK_PCT) / Decimal(100)
    base: dict[str, Any] = {
        "ok": True,
        "outcome": "ok",
        "trading_enabled": False,
        "manual_execution": True,
        "generated_at": generated.isoformat(timespec="seconds"),
        "duration_seconds": round(duration, 2),
        "candidates_analyzed": len(opportunities),
        "bankroll_usdt": float(bankroll),
        "risk_usdt": float(risk_cap),
        "risk_pct": RISK_PCT,
        "counts": counts or {},
        "watchlist_included": list((counts or {}).get("watchlist_included") or []),
        "notes": notes[:4],
        "signal": None,
        "best": _best_summary(opportunities[0] if opportunities else None),
    }
    if not opportunities:
        base["reason"] = "Nenhum candidato passou na triagem/análise profunda."
        return base

    sizing_reasons: list[str] = []
    for opp in opportunities:  # já ordenado por score desc
        minimum = score_min_signal(opp.symbol)
        if opp.score < minimum:
            continue
        if hard_rejections(opp):
            continue
        rules = rules_by_symbol.get(opp.symbol)
        if rules is None:
            sizing_reasons.append(f"{opp.symbol}: regras do símbolo indisponíveis")
            continue
        # Mesmo stop do robô automático: 1,25x ATR 1h, piso de 0,35%.
        stop_distance = max(opp.atr_value * Decimal("1.25"),
                            opp.price * Decimal("0.0035"))
        sized, reasons = bot.size_order(
            rules, opp.side, opp.price, stop_distance, bankroll,
            risk_cap_override=risk_cap, take_profit_r=TAKE_PROFIT_R,
            cost_rate=FEE_RATE_ROUND_TRIP,
            max_notional_override=max(Decimal("10"), bankroll * 2),
            margin_cap_override=bankroll * Decimal("0.50"))
        if sized is None:
            sizing_reasons.append(
                f"{opp.symbol}: dimensionamento recusou — {'; '.join(reasons)}")
            continue
        # RR real depois do tick: alvo é 4R; tick grosso pode aparar
        # um pouco, mas abaixo de 3,5R o sinal não sai.
        risk_dist = abs(opp.price - sized.stop_price)
        reward_dist = abs(sized.take_profit_price - opp.price)
        reward_risk = float(reward_dist / risk_dist) if risk_dist > 0 else 0.0
        if reward_risk < 3.5:
            sizing_reasons.append(
                f"{opp.symbol}: RR {reward_risk:.2f} abaixo de 3,5 após tick (alvo 4R)")
            continue
        valid_until = generated + timedelta(minutes=ENTRY_VALID_MINUTES)
        base["signal"] = {
            "signal_id": _signal_id(opp.symbol, opp.side, now_epoch),
            "symbol": opp.symbol,
            "from_watchlist": opp.symbol in bot.WATCHLIST,
            "market": getattr(opp, "market", "futures"),
            "side": opp.side,
            "score": opp.score,
            "score_min_signal": minimum,
            "current_price": bot.fmt_decimal(opp.price),
            "entry": {
                "type": "market",
                "suggested_price": bot.fmt_decimal(opp.price),
                "valid_minutes": ENTRY_VALID_MINUTES,
                "valid_until": valid_until.isoformat(timespec="seconds"),
            },
            "stop_loss": bot.fmt_decimal(sized.stop_price),
            "take_profit": bot.fmt_decimal(sized.take_profit_price),
            "stop_distance_pct": round(float(risk_dist / opp.price) * 100, 3),
            "reward_risk": round(reward_risk, 2),
            "rr": 4,
            "risk_pct": RISK_PCT,
            "leverage": sized.leverage,
            "margin_mode": "isolated",
            "margin_usdt": round(float(sized.margin), 4),
            "notional_usdt": round(float(sized.notional), 4),
            "quantity": bot.fmt_decimal(sized.quantity),
            "estimated_risk_usdt": round(float(sized.estimated_risk), 4),
            "risk_cap_usdt": float(risk_cap),
            "risk_usdt": float(risk_cap),
            "bankroll_usdt": float(bankroll),
            "funding_rate_pct": round(float(opp.funding_rate or 0.0) * 100, 4),
            "reasons": list(opp.reasons)[:4],
            "warnings": [
                "Execução manual: confira o preço no app antes de entrar; "
                f"se passar de {ENTRY_VALID_MINUTES} min ou o preço andar "
                "muito, não entre e peça um sinal novo.",
                "Margem isolada, máximo 3 posições simultâneas; coloque stop loss e "
                "take profit logo depois de abrir.",
                "Risco estimado inclui taxas/slippage aproximados; "
                "slippage real pode ser maior. Sem promessa de lucro.",
            ],
        }
        base["reason"] = (
            f"{opp.symbol} {opp.side} score {opp.score:.1f} passou no "
            f"corte de sinal ({minimum:.0f}), sem rejeição dura e com "
            "dimensionamento dentro dos limites.")
        return base

    best = opportunities[0]
    minimum = score_min_signal(best.symbol)
    if best.score < minimum:
        base["reason"] = (
            f"Melhor candidato {best.symbol} {best.side} com score "
            f"{best.score:.1f}, abaixo do corte de sinal ({minimum:.0f}). "
            "Sem sinal agora.")
    elif hard_rejections(best):
        base["reason"] = (
            f"Melhor candidato {best.symbol} {best.side} score "
            f"{best.score:.1f} bloqueado por rejeição dura: "
            f"{'; '.join(hard_rejections(best))}. Sem sinal agora.")
    elif sizing_reasons:
        base["reason"] = "Sem sinal: " + " | ".join(sizing_reasons[:3])
    else:
        base["reason"] = "Nenhum candidato passou em todos os filtros de sinal."
    return base


def _error_payload(exc: Exception, duration: float,
                   bankroll: Decimal = BANKROLL) -> dict[str, Any]:
    if isinstance(exc, bot.BinanceError) and exc.status in (418, 429, 451):
        payload: dict[str, Any] = {
            "ok": False,
            "outcome": f"binance_http_{exc.status}",
            "status_http": exc.status,
            "trading_enabled": False,
            "manual_execution": True,
            "bankroll_usdt": float(bankroll),
            "risk_usdt": float(bankroll) * RISK_PCT / 100,
            "signal": None,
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
                "manual_execution": True, "signal": None,
                "duration_seconds": round(duration, 2)}
    return {"ok": False, "outcome": f"network_error_{type(exc).__name__}",
            "trading_enabled": False, "manual_execution": True,
            "signal": None, "duration_seconds": round(duration, 2)}


def run_signal_endpoint(
    scan_fn: Callable[[], tuple[list[Any], list[str], dict[str, Any]]] = _default_scan,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    cache: Optional[dict[str, Any]] = None,
    bankroll: Decimal = BANKROLL,
) -> tuple[int, dict[str, Any]]:
    """GET público com cache de 4 min/instância e por banca."""
    store = _cache if cache is None else cache
    entries = store.setdefault("entries", {})
    cache_key = str(bankroll.normalize())
    with _cache_lock:
        now = clock()
        entry = entries.get(cache_key) or {}
        stored_at = entry.get("stored_at")
        if stored_at is not None and entry.get("payload") is not None:
            age = now - stored_at
            if age < CACHE_TTL_SECONDS:
                payload = copy.deepcopy(entry["payload"])
                payload["cached"] = True
                payload["cache_age_seconds"] = round(age, 1)
                return 200, payload
        started = clock()
        try:
            result = scan_fn()
            opportunities, notes, rules = result[0], result[1], result[2]
            counts = result[3] if len(result) > 3 else {}
            payload = build_signal_payload(
                opportunities, notes, rules,
                now_epoch=wall_clock(), duration=clock() - started,
                counts=counts, bankroll=bankroll)
        except Exception as exc:  # BinanceError ou rede: sem retry, sem detalhe
            payload = _error_payload(exc, clock() - started, bankroll)
        payload["cached"] = False
        payload["cache_age_seconds"] = 0.0
        entries[cache_key] = {"stored_at": clock(),
                              "payload": copy.deepcopy(payload)}
        return 200, payload


class handler(BaseHTTPRequestHandler):  # noqa: N801 (nome exigido pela Vercel)
    server_version = "escritorio-trade-bot/1.0"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        # CDN pode segurar 4 min também: menos chamadas à Binance.
        self.send_header("Cache-Control",
                         "public, max-age=60, s-maxage=240")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        query = parse_qs(urlparse(self.path).query)
        raw = (query.get("bankroll") or [None])[0]
        try:
            bankroll = parse_bankroll(raw)
        except ValueError:
            self._send_json(400, {
                "ok": False, "outcome": "invalid_bankroll",
                "trading_enabled": False, "manual_execution": True,
                "signal": None,
                "reason": "bankroll deve ser número entre 1 e 100000 "
                          "(ex.: ?bankroll=5.21)."})
            return
        _status, payload = run_signal_endpoint(bankroll=bankroll)
        self._send_json(200, payload)

    def do_POST(self) -> None:  # noqa: N802
        self._send_json(405, {"ok": False, "outcome": "method_not_allowed",
                              "trading_enabled": False, "signal": None})

    def log_message(self, format: str, *args: Any) -> None:
        pass
