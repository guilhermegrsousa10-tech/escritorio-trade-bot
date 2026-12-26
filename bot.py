#!/usr/bin/env python3
"""Escritório de Trade — robô Binance USDⓈ-M Futures para GitHub Actions.

Segurança por padrão: TRADING_ENABLED precisa ser exatamente "true" para
qualquer ordem real. Sem secrets, os modos check/scan apenas informam/analisam.
Nunca registra API key, chave privada ou assinatura.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
from typing import Any, Iterable, Optional

BASE_URL = os.environ.get("BINANCE_FAPI_BASE", "https://fapi.binance.com").rstrip("/")
SPOT_BASE_URL = os.environ.get("BINANCE_SPOT_BASE", "https://api.binance.com").rstrip("/")
TZ_BR = timezone(timedelta(hours=-3))
USER_AGENT = "escritorio-trade-bot/1.0"

# Regras aprovadas para o teste.
TEST_BANKROLL = Decimal("5")
MAX_DAILY_LOSS = Decimal("0.50")
COMMON_RISK = Decimal("0.10")
MAJOR_RISK = Decimal("0.25")
COMMON_MAX_NOTIONAL = Decimal("10")
COMMON_MAX_LEVERAGE = 5
ETH_MAX_LEVERAGE = 10
BTC_MAX_LEVERAGE = 20
COMMON_SCORE_MIN = 72.0
MAJOR_SCORE_MIN = 82.0
MAX_MARGIN_FRACTION = Decimal("0.50")
MAX_MARGIN_USDT = Decimal("2.50")
ROUND_TRIP_COST_RATE = Decimal("0.0012")  # taxas + slippage estimados (0,12%)
TAKE_PROFIT_R = Decimal("1.8")


class BinanceError(RuntimeError):
    def __init__(self, message: str, code: Optional[int] = None, status: Optional[int] = None,
                 retry_after_seconds: Optional[int] = None,
                 banned_until: Optional[str] = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retry_after_seconds = retry_after_seconds
        self.banned_until = banned_until


# Tetos de segurança para o backoff 429/418 (bans da Binance vão de
# minutos a ~3 dias). Sem informação da Binance, esperamos um mínimo
# conservador em vez de martelar a API a cada 5 minutos.
MAX_BACKOFF_SECONDS = 3 * 24 * 3600 + 3600
DEFAULT_BACKOFF_SECONDS = {429: 60, 418: 15 * 60}


def _iso_utc(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat(timespec="seconds")


def parse_retry_after(value: Optional[str], now_epoch: Optional[float] = None) -> Optional[int]:
    """Retry-After pode vir em segundos ou como data HTTP. None se inválido."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return min(int(value), MAX_BACKOFF_SECONDS)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = time.time() if now_epoch is None else now_epoch
    return max(0, min(int(when.timestamp() - now), MAX_BACKOFF_SECONDS))


def parse_banned_until(message: str, now_epoch: Optional[float] = None) -> Optional[float]:
    """Extrai o fim do ban da mensagem da Binance, se houver.

    Formatos conhecidos: "IP banned until 1735689600000" (ms) ou em
    segundos. Só devolve timestamps plausíveis (futuro próximo), para
    nunca expor número estranho vindo do corpo do erro.
    """
    if not message:
        return None
    now = time.time() if now_epoch is None else now_epoch
    match = re.search(r"banned until\s+(\d{10,16})", message, re.IGNORECASE)
    if match:
        raw = int(match.group(1))
        epoch = raw / 1000.0 if raw > 10_000_000_000 else float(raw)
        if now - 60 <= epoch <= now + MAX_BACKOFF_SECONDS:
            return epoch
        return None
    match = re.search(
        r"banned until\s+(\d{4}-\d{2}-\d{2}[T ][0-9:]{8}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)",
        message, re.IGNORECASE)
    if match:
        try:
            when = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
        except ValueError:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        epoch = when.timestamp()
        if now - 60 <= epoch <= now + MAX_BACKOFF_SECONDS:
            return epoch
    return None


def rate_limit_backoff(status: int, headers: Any, message: str,
                       now_epoch: Optional[float] = None) -> tuple[int, str]:
    """Calcula (retry_after_seconds, banned_until_iso) para HTTP 429/418."""
    now = time.time() if now_epoch is None else now_epoch
    retry_after = None
    if headers is not None:
        try:
            retry_after = parse_retry_after(headers.get("Retry-After"), now)
        except Exception:
            retry_after = None
    banned_epoch = parse_banned_until(message, now)
    if banned_epoch is not None:
        retry_after = max(retry_after or 0, int(banned_epoch - now))
    if not retry_after:
        retry_after = DEFAULT_BACKOFF_SECONDS.get(status, 60)
    retry_after = max(1, min(int(retry_after), MAX_BACKOFF_SECONDS))
    return retry_after, _iso_utc(now + retry_after)


class UncertainWriteError(BinanceError):
    """Escrita sem resposta conclusiva: verificar estado antes de repetir."""


def dec(value: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal(default)


def fmt_decimal(value: Decimal) -> str:
    text = format(value.normalize(), "f") if value != 0 else "0"
    return text


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def round_to_tick(value: Decimal, tick: Decimal, direction: str) -> Decimal:
    """direction: 'down' (stop long/alvo short) ou 'up' (stop short/alvo long)."""
    if tick <= 0:
        return value
    fn = floor_to_step if direction == "down" else ceil_to_step
    return fn(value, tick)


@dataclass
class SymbolRules:
    symbol: str
    status: str
    contract_type: str
    quote_asset: str
    margin_asset: str
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal
    price_precision: int = 8
    quantity_precision: int = 8

    @classmethod
    def from_exchange_info(cls, raw: dict[str, Any]) -> "SymbolRules":
        filters = {f.get("filterType"): f for f in raw.get("filters", [])}
        price_f = filters.get("PRICE_FILTER", {})
        lot_f = filters.get("LOT_SIZE", {})
        market_lot = filters.get("MARKET_LOT_SIZE", {})
        notional_f = filters.get("MIN_NOTIONAL", {}) or filters.get("NOTIONAL", {})
        step = dec(lot_f.get("stepSize"), "0")
        market_step = dec(market_lot.get("stepSize"), "0")
        if market_step > step:
            step = market_step
        min_qty = max(dec(lot_f.get("minQty")), dec(market_lot.get("minQty")))
        max_candidates = [dec(lot_f.get("maxQty")), dec(market_lot.get("maxQty"))]
        max_candidates = [x for x in max_candidates if x > 0]
        return cls(
            symbol=str(raw.get("symbol", "")),
            status=str(raw.get("status", "")),
            contract_type=str(raw.get("contractType", "SPOT")),
            quote_asset=str(raw.get("quoteAsset", "")),
            margin_asset=str(raw.get("marginAsset") or raw.get("quoteAsset", "")),
            tick_size=dec(price_f.get("tickSize")),
            step_size=step,
            min_qty=min_qty,
            max_qty=min(max_candidates) if max_candidates else Decimal("0"),
            min_notional=dec(notional_f.get("notional") or notional_f.get("minNotional")),
            price_precision=int(raw.get("pricePrecision", 8)),
            quantity_precision=int(raw.get("quantityPrecision", 8)),
        )


def max_leverage_for(symbol: str) -> int:
    if symbol == "BTCUSDT":
        return BTC_MAX_LEVERAGE
    if symbol == "ETHUSDT":
        return ETH_MAX_LEVERAGE
    return COMMON_MAX_LEVERAGE


def risk_cap_for(symbol: str) -> Decimal:
    return MAJOR_RISK if symbol in {"BTCUSDT", "ETHUSDT"} else COMMON_RISK


def score_min_for(symbol: str) -> float:
    return MAJOR_SCORE_MIN if symbol in {"BTCUSDT", "ETHUSDT"} else COMMON_SCORE_MIN


@dataclass
class SizedOrder:
    quantity: Decimal
    notional: Decimal
    leverage: int
    margin: Decimal
    estimated_risk: Decimal
    stop_price: Decimal
    take_profit_price: Decimal


def size_order(
    rules: SymbolRules,
    side: str,
    entry_price: Decimal,
    stop_distance: Decimal,
    available_balance: Decimal,
    risk_cap_override: Optional[Decimal] = None,
    take_profit_r: Decimal = TAKE_PROFIT_R,
) -> tuple[Optional[SizedOrder], list[str]]:
    """Dimensiona pela perda máxima, respeitando filtros e margem isolada."""
    reasons: list[str] = []
    if entry_price <= 0 or stop_distance <= 0:
        return None, ["preço ou distância do stop inválidos"]
    if available_balance <= 0:
        return None, ["saldo disponível zerado"]
    stop_pct = stop_distance / entry_price
    if stop_pct < Decimal("0.002"):
        return None, ["stop perto demais do preço (ruído/taxas dominam)"]
    if stop_pct > Decimal("0.08"):
        return None, ["stop longe demais para a banca de teste"]
    risk_cap = risk_cap_override if risk_cap_override is not None else risk_cap_for(rules.symbol)
    # Perda no stop + custo estimado de ida/volta precisa caber no teto.
    desired_notional = risk_cap / (stop_pct + ROUND_TRIP_COST_RATE)
    if rules.symbol not in {"BTCUSDT", "ETHUSDT"}:
        desired_notional = min(desired_notional, COMMON_MAX_NOTIONAL)
    target_notional = max(desired_notional, rules.min_notional)
    quantity = floor_to_step(target_notional / entry_price, rules.step_size)
    if quantity < rules.min_qty:
        quantity = ceil_to_step(rules.min_qty, rules.step_size)
    if rules.max_qty > 0 and quantity > rules.max_qty:
        quantity = floor_to_step(rules.max_qty, rules.step_size)
    notional = quantity * entry_price
    if notional < rules.min_notional:
        # Um passo a mais pode atingir o mínimo sem estourar o risco.
        quantity += rules.step_size
        notional = quantity * entry_price
    if quantity <= 0 or notional < rules.min_notional:
        return None, [f"não atinge o notional mínimo de {fmt_decimal(rules.min_notional)} USDT"]
    estimated_risk = notional * (stop_pct + ROUND_TRIP_COST_RATE)
    if estimated_risk > risk_cap:
        return None, [
            f"risco mínimo estimado {estimated_risk:.3f} USDT acima do teto "
            f"{fmt_decimal(risk_cap)} USDT"
        ]
    margin_cap = min(MAX_MARGIN_USDT, available_balance * MAX_MARGIN_FRACTION)
    if margin_cap <= 0:
        return None, ["margem permitida zerada"]
    leverage_needed = int((notional / margin_cap).to_integral_value(rounding=ROUND_CEILING))
    leverage = max(1, leverage_needed)
    if leverage > max_leverage_for(rules.symbol):
        return None, [
            f"precisaria de {leverage}x, acima do teto de "
            f"{max_leverage_for(rules.symbol)}x para {rules.symbol}"
        ]
    margin = notional / Decimal(leverage)
    if margin >= available_balance:
        return None, ["margem usaria a banca inteira"]
    if side == "LONG":
        stop_raw = entry_price - stop_distance
        tp_raw = entry_price + stop_distance * take_profit_r
        stop_price = round_to_tick(stop_raw, rules.tick_size, "down")
        tp_price = round_to_tick(tp_raw, rules.tick_size, "up")
    else:
        stop_raw = entry_price + stop_distance
        tp_raw = entry_price - stop_distance * take_profit_r
        stop_price = round_to_tick(stop_raw, rules.tick_size, "up")
        tp_price = round_to_tick(tp_raw, rules.tick_size, "down")
    if stop_price <= 0 or tp_price <= 0:
        return None, ["stop/alvo resultou em preço inválido"]
    return SizedOrder(quantity, notional, leverage, margin, estimated_risk, stop_price, tp_price), reasons


def daily_loss_exceeded(realized_today: Decimal) -> bool:
    return realized_today <= -MAX_DAILY_LOSS


def sign_payload(private_key_pem: str, payload: str) -> str:
    """Assina com Ed25519 e devolve base64 (formato aceito pela Binance)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    pem = private_key_pem.strip().replace("\\n", "\n")
    if "BEGIN" not in pem:
        pem = "-----BEGIN PRIVATE KEY-----\n" + pem + "\n-----END PRIVATE KEY-----"
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise BinanceError("BINANCE_PRIVATE_KEY não é uma chave privada Ed25519 válida.")
    signature = key.sign(payload.encode())
    return base64.b64encode(signature).decode()


class BinanceClient:
    def __init__(self, api_key: str = "", private_key_pem: str = "", timeout: int = 20,
                 base_url: str = ""):
        self.api_key = api_key.strip()
        self.private_key_pem = private_key_pem.strip()
        self.timeout = timeout
        self.base_url = (base_url or BASE_URL).rstrip("/")
        self._time_offset_ms = 0

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.private_key_pem)

    def _request(self, method: str, path: str, params: Optional[dict[str, Any]] = None,
                 signed: bool = False, write: bool = False) -> Any:
        params = dict(params or {})
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if signed:
            if not self.has_credentials:
                raise BinanceError("Secrets da Binance ausentes.")
            params["recvWindow"] = 10000
            params["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
            payload = urllib.parse.urlencode(params)
            params["signature"] = sign_payload(self.private_key_pem, payload)
            headers["X-MBX-APIKEY"] = self.api_key
        query = urllib.parse.urlencode(params)
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        request = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            code: Optional[int] = None
            message = body[:300]
            try:
                parsed = json.loads(body)
                code = int(parsed.get("code")) if parsed.get("code") is not None else None
                message = str(parsed.get("msg") or message)
            except Exception:
                pass
            if exc.code in (429, 418):
                # Rate limit/ban de IP: não ecoa o corpo do erro (pode
                # conter IP); expõe só quanto esperar e até quando.
                retry_after, banned_until = rate_limit_backoff(
                    exc.code, getattr(exc, "headers", None), message)
                raise BinanceError(
                    f"Binance HTTP {exc.code} código {code}: limite de pedidos/ban "
                    f"temporário do IP; aguardar {retry_after}s (até {banned_until}).",
                    code, exc.code,
                    retry_after_seconds=retry_after,
                    banned_until=banned_until) from None
            # Nunca ecoa query/assinatura; só código e mensagem da Binance.
            raise BinanceError(f"Binance HTTP {exc.code} código {code}: {message}", code, exc.code) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if write:
                raise UncertainWriteError(f"Resposta incerta em escrita ({method} {path}): {exc}") from None
            raise BinanceError(f"Falha de rede em {method} {path}: {exc}") from None

    def sync_time(self) -> None:
        try:
            data = self.public_get("/fapi/v1/time")
            server_ms = int(data.get("serverTime", 0))
            if server_ms:
                self._time_offset_ms = server_ms - int(time.time() * 1000)
        except BinanceError as exc:
            if exc.status in (418, 429, 451):
                # Ban/restrição de IP: parar aqui, nunca seguir chamando
                # endpoints assinados durante o ban (sem retry).
                raise
            self._time_offset_ms = 0
        except Exception:
            self._time_offset_ms = 0

    def public_get(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        return self._request("GET", path, params)

    def signed_get(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        return self._request("GET", path, params, signed=True)

    def signed_write(self, method: str, path: str, params: dict[str, Any]) -> Any:
        return self._request(method, path, params, signed=True, write=True)


# ---------------------------------------------------------------- indicadores
@dataclass
class Candle:
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    quote_volume: float
    taker_buy_quote: float


def parse_klines(raw: Iterable[Any]) -> list[Candle]:
    candles: list[Candle] = []
    for row in raw or []:
        try:
            candles.append(Candle(
                open_time=int(row[0]), open=float(row[1]), high=float(row[2]),
                low=float(row[3]), close=float(row[4]), volume=float(row[5]),
                quote_volume=float(row[7]), taker_buy_quote=float(row[10]),
            ))
        except (TypeError, ValueError, IndexError):
            continue
    return candles


def ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for value in values[1:]:
        out.append(value * k + out[-1] * (1 - k))
    return out


def rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = statistics.fmean(gains[:period])
    avg_loss = statistics.fmean(losses[:period])
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def atr(candles: list[Candle], period: int = 14) -> float:
    if len(candles) < 2:
        return 0.0
    ranges = []
    for i in range(1, len(candles)):
        c, prev = candles[i], candles[i - 1]
        ranges.append(max(c.high - c.low, abs(c.high - prev.close), abs(c.low - prev.close)))
    if len(ranges) <= period:
        return statistics.fmean(ranges)
    value = statistics.fmean(ranges[:period])
    for item in ranges[period:]:
        value = (value * (period - 1) + item) / period
    return value


def adx(candles: list[Candle], period: int = 14) -> float:
    if len(candles) < period * 2:
        return 0.0
    trs, plus_dm, minus_dm = [], [], []
    for i in range(1, len(candles)):
        c, prev = candles[i], candles[i - 1]
        up, down = c.high - prev.high, prev.low - c.low
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        trs.append(max(c.high - c.low, abs(c.high - prev.close), abs(c.low - prev.close)))
    def smooth(values: list[float]) -> float:
        total = sum(values[:period])
        for value in values[period:]:
            total = total - total / period + value
        return total
    tr_sum, plus_sum, minus_sum = smooth(trs), smooth(plus_dm), smooth(minus_dm)
    if tr_sum == 0:
        return 0.0
    plus_di, minus_di = 100 * plus_sum / tr_sum, 100 * minus_sum / tr_sum
    if plus_di + minus_di == 0:
        return 0.0
    return 100 * abs(plus_di - minus_di) / (plus_di + minus_di)


def clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


@dataclass
class TimeframeView:
    label: str
    trend: float          # -1..1
    momentum: float       # -1..1
    rsi_value: float
    atr_pct: float
    volume_ratio: float
    structure: float      # -1..1
    stretched: float      # 0..1 (longe da EMA21 em ATRs)
    support_dist_pct: float
    resistance_dist_pct: float
    last_close: float


def analyze_timeframe(label: str, candles: list[Candle]) -> Optional[TimeframeView]:
    # Ignora o candle ainda aberto para reduzir sinal falso.
    closed = candles[:-1] if len(candles) > 60 else candles
    if len(closed) < 55:
        return None
    closes = [c.close for c in closed]
    price = closes[-1]
    ema9, ema21, ema50 = ema(closes, 9), ema(closes, 21), ema(closes, 50)
    atr_value = atr(closed)
    atr_pct = atr_value / price if price else 0.0
    slope = (ema21[-1] - ema21[-6]) / price if price else 0.0
    alignment = (
        (1 if ema9[-1] > ema21[-1] else -1)
        + (1 if ema21[-1] > ema50[-1] else -1)
        + (1 if price > ema21[-1] else -1)
    ) / 3.0
    trend = clamp(alignment * 0.7 + clamp(slope / 0.01, -1, 1) * 0.3, -1, 1)
    rsi_value = rsi(closes)
    macd_line = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    macd_hist = macd_line[-1] - ema(macd_line, 9)[-1]
    momentum = clamp(
        (rsi_value - 50) / 35.0 * 0.6
        + clamp(macd_hist / price / 0.002, -1, 1) * 0.4 if price else 0,
        -1, 1,
    )
    recent = closed[-20:]
    resistance = max(c.high for c in recent)
    support = min(c.low for c in recent)
    prior = closed[-21:-1]
    prior_resistance = max(c.high for c in prior)
    prior_support = min(c.low for c in prior)
    structure = 0.0
    if price > prior_resistance:
        structure = 1.0       # rompimento de máxima
    elif price < prior_support:
        structure = -1.0      # rompimento de mínima
    elif abs(price - ema21[-1]) <= 0.6 * atr_value and trend > 0.3:
        structure = 0.55      # pullback saudável em tendência de alta
    elif abs(price - ema21[-1]) <= 0.6 * atr_value and trend < -0.3:
        structure = -0.55
    else:
        position_in_range = (price - support) / (resistance - support) if resistance > support else 0.5
        structure = clamp((position_in_range - 0.5) * 0.8, -1, 1)
    volumes = [c.quote_volume for c in closed[-21:-1]]
    volume_ratio = closed[-1].quote_volume / statistics.fmean(volumes) if volumes and statistics.fmean(volumes) else 1.0
    stretched = abs(price - ema21[-1]) / atr_value if atr_value else 0.0
    return TimeframeView(
        label=label, trend=trend, momentum=momentum, rsi_value=rsi_value,
        atr_pct=atr_pct, volume_ratio=volume_ratio, structure=structure,
        stretched=stretched,
        support_dist_pct=(price - support) / price if price else 0.0,
        resistance_dist_pct=(resistance - price) / price if price else 0.0,
        last_close=price,
    )


@dataclass
class Opportunity:
    symbol: str
    side: str
    score: float
    price: Decimal
    atr_value: Decimal
    departments: dict[str, float] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    rejections: list[str] = field(default_factory=list)
    funding_rate: float = 0.0
    quote_volume_24h: float = 0.0
    spread_pct: float = 0.0
    sized: Optional[SizedOrder] = None
    # Métricas cruas p/ filtros duros do endpoint de sinal manual
    # (api/signal.py), sem precisar parsear texto de reasons/rejections.
    stretched_atr: float = 0.0      # maior distância da EMA21 em ATRs
    rsi_1h: float = 50.0
    atr_pct_1h: float = 0.0
    timeframe_conflict: bool = False
    market: str = "futures"  # "futures" | "spot"


def score_symbol(
    symbol: str,
    views: dict[str, TimeframeView],
    regime: float,
    relative_strength: float,
    funding_rate: float,
    oi_change_pct: Optional[float],
    long_short_ratio: Optional[float],
    taker_ratio: Optional[float],
    quote_volume_24h: float,
    spread_pct: float,
    market: str = "futures",
) -> Opportunity:
    """Score explicável 0-100 por departamento; direção vem da confluência."""
    weights = {"15m": 0.25, "1h": 0.45, "4h": 0.30}
    direction = sum(
        (v.trend * 0.55 + v.momentum * 0.25 + v.structure * 0.20) * weights.get(k, 0.2)
        for k, v in views.items()
    )
    side = "LONG" if direction >= 0 else "SHORT"
    sign = 1.0 if side == "LONG" else -1.0
    trend_pts = 25 * clamp(0.5 + 0.5 * sign * sum(v.trend * weights.get(k, .2) for k, v in views.items()), 0, 1)
    momentum_pts = 20 * clamp(0.5 + 0.5 * sign * sum(v.momentum * weights.get(k, .2) for k, v in views.items()), 0, 1)
    structure_pts = 15 * clamp(0.5 + 0.5 * sign * sum(v.structure * weights.get(k, .2) for k, v in views.items()), 0, 1)
    volume_ratio = views.get("1h", next(iter(views.values()))).volume_ratio
    liquidity_pts = 15 * clamp(
        0.45 * clamp(math.log10(max(quote_volume_24h, 1)) / 8.0, 0, 1)
        + 0.35 * clamp(volume_ratio / 1.8, 0, 1)
        + 0.20 * clamp(1 - spread_pct / 0.0015, 0, 1), 0, 1)
    # Derivativos: funding contra a multidão ajuda; a favor em extremo penaliza.
    funding_aligned = -sign * funding_rate  # positivo = recebemos funding
    deriv = 0.5 + clamp(funding_aligned / 0.001, -0.35, 0.35)
    if oi_change_pct is not None:
        deriv += 0.15 * clamp(sign * oi_change_pct / 5.0, -1, 1) * (1 if abs(direction) > 0.2 else 0)
    if long_short_ratio:
        crowd = math.log(long_short_ratio)  # >0 multidão long
        deriv += -0.12 * clamp(sign * crowd, -1, 1)
    if taker_ratio:
        deriv += 0.13 * clamp(sign * math.log(max(taker_ratio, 0.01)), -1, 1)
    deriv_pts = 10 * clamp(deriv, 0, 1)
    regime_pts = 10 * clamp(0.5 + 0.30 * sign * regime + 0.45 * clamp(sign * relative_strength / 0.05, -1, 1), 0, 1)
    atr_pct = views.get("1h", next(iter(views.values()))).atr_pct
    cost_pts = 5 * clamp(1 - spread_pct / 0.001 - max(0.0, atr_pct - 0.03) * 8, 0, 1)
    departments = {
        "Tendência": round(trend_pts, 1), "Momentum": round(momentum_pts, 1),
        "Estrutura": round(structure_pts, 1), "Volume/liquidez": round(liquidity_pts, 1),
        "Derivativos": round(deriv_pts, 1), "Regime/força relativa": round(regime_pts, 1),
        "Custo/risco": round(cost_pts, 1),
    }
    score = sum(departments.values())
    reasons: list[str] = []
    rejections: list[str] = []
    main = views.get("1h")
    if main:
        reasons.append(f"1h tendência {main.trend:+.2f}, RSI {main.rsi_value:.0f}, ATR {main.atr_pct*100:.2f}%")
    if "4h" in views:
        reasons.append(f"4h tendência {views['4h'].trend:+.2f}")
    reasons.append(f"funding {funding_rate*100:+.3f}%")
    # Penalidades de robustez.
    stretched = max((v.stretched for v in views.values()), default=0)
    if stretched > 2.2:
        penalty = min(12.0, (stretched - 2.2) * 5)
        score -= penalty
        rejections.append(f"esticado da média ({stretched:.1f} ATR, -{penalty:.0f})")
    if sign * funding_rate > 0.0008:
        score -= 8
        rejections.append("funding extremo contra a posição (-8)")
    if atr_pct > 0.045:
        score -= 10
        rejections.append("volatilidade anormal no 1h (-10)")
    if atr_pct < 0.0015:
        score -= 6
        rejections.append("volatilidade baixa demais para pagar custos (-6)")
    if spread_pct > 0.0008:
        score -= 8
        rejections.append(f"spread alto ({spread_pct*100:.3f}%, -8)")
    if quote_volume_24h < 3_000_000:
        score -= 10
        rejections.append("liquidez 24h baixa (-10)")
    # Conflito entre timeframes derruba a qualidade.
    trends = [v.trend for v in views.values()]
    timeframe_conflict = bool(
        trends and max(trends) > 0.35 and min(trends) < -0.35)
    if timeframe_conflict:
        score -= 8
        rejections.append("timeframes em conflito (-8)")
    price = Decimal(str(main.last_close)) if main else Decimal("0")
    atr_value = Decimal(str((main.atr_pct * main.last_close) if main else 0))
    return Opportunity(
        symbol=symbol, side=side, score=round(clamp(score), 1), price=price,
        atr_value=atr_value, departments=departments, reasons=reasons,
        rejections=rejections, funding_rate=funding_rate,
        quote_volume_24h=quote_volume_24h, spread_pct=spread_pct,
        stretched_atr=round(stretched, 2),
        rsi_1h=round(main.rsi_value, 1) if main else 50.0,
        atr_pct_1h=atr_pct,
        timeframe_conflict=timeframe_conflict, market=market,
    )


# ------------------------------------------------------------------- scanner
def fetch_market_snapshot(client: BinanceClient, max_workers: int = 1) -> dict[str, Any]:
    paths = {
        "exchange": "/fapi/v1/exchangeInfo",
        "tickers": "/fapi/v1/ticker/24hr",
        "premiums": "/fapi/v1/premiumIndex",
        "books": "/fapi/v1/ticker/bookTicker",
    }
    if max_workers > 1:
        # 4 chamadas públicas independentes em paralelo (Vercel: tempo curto).
        with ThreadPoolExecutor(max_workers=min(max_workers, len(paths))) as pool:
            futures = {pool.submit(client.public_get, path): key
                       for key, path in paths.items()}
            results = {}
            for future in as_completed(futures):
                results[futures[future]] = future.result()  # 418/429/451 propagam
        exchange, tickers = results["exchange"], results["tickers"]
        premiums, books = results["premiums"], results["books"]
    else:
        exchange = client.public_get(paths["exchange"])
        tickers = client.public_get(paths["tickers"])
        premiums = client.public_get(paths["premiums"])
        books = client.public_get(paths["books"])
    return {
        "rules": {s["symbol"]: SymbolRules.from_exchange_info(s) for s in exchange.get("symbols", [])},
        "tickers": {t["symbol"]: t for t in tickers if isinstance(t, dict) and "symbol" in t},
        "premiums": {p["symbol"]: p for p in premiums if isinstance(p, dict) and "symbol" in p},
        "books": {b["symbol"]: b for b in books if isinstance(b, dict) and "symbol" in b},
    }


def eligible_symbols(snapshot: dict[str, Any]) -> list[str]:
    out = []
    for symbol, rules in snapshot["rules"].items():
        if (
            rules.status == "TRADING" and rules.contract_type == "PERPETUAL"
            and rules.quote_asset == "USDT" and rules.margin_asset == "USDT"
            and symbol.endswith("USDT")
        ):
            out.append(symbol)
    return out


# Bases que não fazem sentido como sinal Spot LONG: stablecoins e
# tokens alavancados (UP/DOWN/BULL/BEAR).
_SPOT_EXCLUDED_BASES = {
    "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "USD1", "EUR", "GBP",
    "AEUR", "XUSD", "BFUSD", "USDE", "PYUSD",
}
_SPOT_LEVERAGED_SUFFIXES = ("UP", "DOWN", "BULL", "BEAR")


def fetch_spot_snapshot(client: BinanceClient, max_workers: int = 1) -> dict[str, Any]:
    """Snapshot Spot público (api.binance.com): exchangeInfo + ticker
    24h de todos os pares + bookTicker. Pesos Spot são separados dos
    de Futuros; são 3 chamadas por scan, sem retry em erro."""
    paths = {
        "exchange": "/api/v3/exchangeInfo",
        "tickers": "/api/v3/ticker/24hr",
        "books": "/api/v3/ticker/bookTicker",
    }
    if max_workers > 1:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(paths))) as pool:
            futures = {pool.submit(client.public_get, path): key
                       for key, path in paths.items()}
            results = {}
            for future in as_completed(futures):
                results[futures[future]] = future.result()
        exchange, tickers, books = results["exchange"], results["tickers"], results["books"]
    else:
        exchange = client.public_get(paths["exchange"])
        tickers = client.public_get(paths["tickers"])
        books = client.public_get(paths["books"])
    raw_symbols = [x for x in exchange.get("symbols", []) if isinstance(x, dict)]
    return {
        "rules": {x["symbol"]: SymbolRules.from_exchange_info(x)
                  for x in raw_symbols if "symbol" in x},
        "raw": {x["symbol"]: x for x in raw_symbols if "symbol" in x},
        "tickers": {t["symbol"]: t for t in tickers if isinstance(t, dict) and "symbol" in t},
        "books": {b["symbol"]: b for b in books if isinstance(b, dict) and "symbol" in b},
    }


def eligible_spot_symbols(snapshot: dict[str, Any],
                          futures_symbols: set[str]) -> list[str]:
    """Pares Spot USDT negociáveis que NÃO existem em Futuros perpétuo."""
    out = []
    for symbol, raw in snapshot["raw"].items():
        base = str(raw.get("baseAsset", ""))
        if (
            symbol in futures_symbols
            or raw.get("status") != "TRADING"
            or raw.get("quoteAsset") != "USDT"
            or raw.get("isSpotTradingAllowed") is False
            or not symbol.endswith("USDT")
            or base in _SPOT_EXCLUDED_BASES
            or base.endswith(_SPOT_LEVERAGED_SUFFIXES)
        ):
            continue
        out.append(symbol)
    return out


def fetch_views(client: BinanceClient, symbol: str,
                klines_path: str = "/fapi/v1/klines") -> dict[str, TimeframeView]:
    views: dict[str, TimeframeView] = {}
    for interval, limit in (("15m", 120), ("1h", 220), ("4h", 160)):
        raw = client.public_get(klines_path, {"symbol": symbol, "interval": interval, "limit": limit})
        view = analyze_timeframe(interval, parse_klines(raw))
        if view:
            views[interval] = view
    return views


def optional_float(client: BinanceClient, path: str, params: dict[str, Any], key: str) -> Optional[float]:
    try:
        data = client.public_get(path, params)
        row = data[-1] if isinstance(data, list) and data else data
        return float(row[key]) if isinstance(row, dict) and row.get(key) is not None else None
    except BinanceError as exc:
        if exc.status in (418, 429, 451):
            raise
        return None
    except Exception:
        return None


def derivatives_context(client: BinanceClient, symbol: str) -> tuple[Optional[float], Optional[float], Optional[float]]:
    oi_change = None
    try:
        rows = client.public_get("/futures/data/openInterestHist",
                                 {"symbol": symbol, "period": "1h", "limit": 25})
        if isinstance(rows, list) and len(rows) >= 2:
            first = float(rows[0].get("sumOpenInterestValue") or rows[0].get("sumOpenInterest") or 0)
            last = float(rows[-1].get("sumOpenInterestValue") or rows[-1].get("sumOpenInterest") or 0)
            if first > 0:
                oi_change = (last / first - 1) * 100
    except BinanceError as exc:
        if exc.status in (418, 429, 451):
            raise
        oi_change = None
    except Exception:
        oi_change = None
    long_short = optional_float(
        client, "/futures/data/globalLongShortAccountRatio",
        {"symbol": symbol, "period": "1h", "limit": 1}, "longShortRatio")
    taker = optional_float(
        client, "/futures/data/takerlongshortRatio",
        {"symbol": symbol, "period": "1h", "limit": 1}, "buySellRatio")
    return oi_change, long_short, taker


def scan_market(client: BinanceClient, deep_limit: int = 28,
                derivatives_limit: int = 16,
                max_workers: int = 1) -> tuple[list[Opportunity], list[str]]:
    opportunities, notes, _rules = scan_market_with_rules(
        client, deep_limit=deep_limit, derivatives_limit=derivatives_limit,
        max_workers=max_workers)
    return opportunities, notes


def scan_market_with_rules(client: BinanceClient, deep_limit: int = 28,
                           derivatives_limit: int = 16,
                           max_workers: int = 1
                           ) -> tuple[list[Opportunity], list[str],
                                      dict[str, SymbolRules]]:
    opportunities, notes, rules, _counts = _scan_impl(
        client, None, deep_limit, derivatives_limit, max_workers)
    return opportunities, notes, rules


def scan_all_markets_with_rules(
        futures_client: BinanceClient, spot_client: BinanceClient,
        deep_limit: int = 16, derivatives_limit: int = 6,
        max_workers: int = 8
) -> tuple[list[Opportunity], list[str], dict[str, SymbolRules],
           dict[str, Any]]:
    """Futuros (todos os perpétuos USDT) + Spot USDT sem Futuros.

    Triagem leve de TODOS os pares dos dois mercados (ticker 24h +
    book), análise profunda multi-timeframe só nos melhores
    candidatos COMBINADOS (deep_limit no total, BTC/ETH Futuros
    sempre incluídos). Spot é só para sinal LONG (sem short nem
    alavancagem — quem filtra é o endpoint de sinal).
    Se o Spot (api.binance.com) estiver inacessível, o scan de
    Futuros segue normalmente e counts traz spot_status/spot_error;
    sem retry em 418/429/451 em nenhum dos mercados.
    """
    return _scan_impl(futures_client, spot_client, deep_limit,
                      derivatives_limit, max_workers)


def _pre_score(ticker: dict[str, Any], book: dict[str, Any]) -> Optional[float]:
    quote_volume = float(ticker.get("quoteVolume", 0) or 0)
    change = abs(float(ticker.get("priceChangePercent", 0) or 0))
    bid = float(book.get("bidPrice", 0) or 0)
    ask = float(book.get("askPrice", 0) or 0)
    spread = (ask - bid) / ((ask + bid) / 2) if bid > 0 and ask > bid else 1.0
    if quote_volume < 1_500_000 or spread > 0.003:
        return None
    # Liquidez manda; movimento ajuda sem premiar pump isolado.
    return math.log10(max(quote_volume, 1)) + min(change, 25) * 0.03 - spread * 120


def _scan_impl(client: BinanceClient,
               spot_client: Optional[BinanceClient],
               deep_limit: int, derivatives_limit: int,
               max_workers: int
               ) -> tuple[list[Opportunity], list[str],
                          dict[str, SymbolRules], dict[str, Any]]:
    """Scanner público (sem chave, sem ordens).

    max_workers > 1 paraleliza as chamadas públicas com threads — usado
    na Vercel Function, onde o tempo por invocação é curto. Erros
    418/429/451 de Futuros propagam na hora (sem retry); erros do Spot
    só desligam a parte Spot (counts.spot_status), sem quebrar Futuros.
    """
    snapshot = fetch_market_snapshot(client, max_workers=max_workers)
    symbols = eligible_symbols(snapshot)
    notes = [f"{len(symbols)} contratos perpétuos USDT em negociação avaliados na triagem inicial."]
    counts: dict[str, Any] = {
        "futures_pairs_triaged": len(symbols),
        "spot_only_pairs_triaged": 0,
        "deep_analyzed": 0,
        "futures_deep": 0,
        "spot_deep": 0,
        "spot_status": "not_requested",
    }

    spot_snapshot: Optional[dict[str, Any]] = None
    spot_symbols: list[str] = []
    if spot_client is not None:
        try:
            spot_snapshot = fetch_spot_snapshot(spot_client,
                                                max_workers=max_workers)
            spot_symbols = eligible_spot_symbols(spot_snapshot, set(symbols))
            counts["spot_only_pairs_triaged"] = len(spot_symbols)
            counts["spot_status"] = "ok"
            notes.append(
                f"{len(spot_symbols)} pares Spot USDT sem Futuros "
                "avaliados na triagem inicial.")
        except BinanceError as exc:
            counts["spot_status"] = "unavailable"
            counts["spot_error"] = (f"binance_http_{exc.status}"
                                    if exc.status else "binance_error")
            notes.append(
                "Spot indisponível neste scan "
                f"({counts['spot_error']}); sinal segue só com Futuros.")
            spot_snapshot = None
            spot_symbols = []
        except Exception as exc:
            counts["spot_status"] = "unavailable"
            counts["spot_error"] = f"network_error_{type(exc).__name__}"
            notes.append(
                "Spot indisponível neste scan "
                f"({counts['spot_error']}); sinal segue só com Futuros.")
            spot_snapshot = None
            spot_symbols = []

    # Regime geral: BTC + ETH em 4h/1h. As views são reusadas na análise
    # profunda (BTC/ETH sempre entram como candidatos), sem repetir klines.
    regime = 0.0
    benchmark_change: dict[str, float] = {}
    benchmark_views: dict[str, dict[str, TimeframeView]] = {}

    def _regime_views(bench: str) -> dict[str, TimeframeView]:
        return fetch_views(client, bench)

    benches = ["BTCUSDT", "ETHUSDT"]
    for bench in benches:
        ticker = snapshot["tickers"].get(bench, {})
        benchmark_change[bench] = float(ticker.get("priceChangePercent", 0) or 0) / 100.0
    if max_workers > 1:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(_regime_views, b): b for b in benches}
            for future in as_completed(futures):
                bench = futures[future]
                try:
                    benchmark_views[bench] = future.result()
                except BinanceError as exc:
                    if exc.status in (418, 429, 451):
                        raise
                    notes.append(f"Regime {bench} indisponível: {exc}")
                except Exception as exc:
                    notes.append(f"Regime {bench} indisponível: {exc}")
    else:
        for bench in benches:
            try:
                benchmark_views[bench] = _regime_views(bench)
            except BinanceError as exc:
                if exc.status in (418, 429, 451):
                    raise
                notes.append(f"Regime {bench} indisponível: {exc}")
            except Exception as exc:
                notes.append(f"Regime {bench} indisponível: {exc}")
    for bench in benches:
        views = benchmark_views.get(bench) or {}
        if views:
            regime += sum(v.trend for v in views.values()) / len(views)
    regime = clamp(regime / 2.0, -1, 1)
    notes.append(f"Regime BTC/ETH: {regime:+.2f} (-1 baixa, +1 alta).")

    # Triagem combinada: melhores dos dois mercados vão à profunda.
    ranked: list[tuple[float, str, str]] = []  # (pre_score, market, symbol)
    for symbol in symbols:
        score = _pre_score(snapshot["tickers"].get(symbol, {}),
                           snapshot["books"].get(symbol, {}))
        if score is not None:
            ranked.append((score, "futures", symbol))
    if spot_snapshot is not None:
        for symbol in spot_symbols:
            score = _pre_score(spot_snapshot["tickers"].get(symbol, {}),
                               spot_snapshot["books"].get(symbol, {}))
            if score is not None:
                ranked.append((score, "spot", symbol))
    ranked.sort(key=lambda item: item[0], reverse=True)
    candidates: list[tuple[str, str]] = [(m, s) for _, m, s in ranked[:deep_limit]]
    for major in ("BTCUSDT", "ETHUSDT"):
        if major in symbols and ("futures", major) not in candidates:
            candidates.append(("futures", major))
    counts["deep_analyzed"] = len(candidates)
    counts["futures_deep"] = sum(1 for m, _ in candidates if m == "futures")
    counts["spot_deep"] = sum(1 for m, _ in candidates if m == "spot")
    notes.append(
        f"{len(candidates)} candidatos passaram para análise profunda "
        f"multi-timeframe ({counts['futures_deep']} Futuros, "
        f"{counts['spot_deep']} Spot).")
    # Derivativos só nos primeiros Futuros da lista combinada.
    derivatives_symbols = {
        s for m, s in candidates if m == "futures"}
    derivatives_symbols = set(
        [s for m, s in candidates if m == "futures"][:derivatives_limit])

    def _evaluate(market: str, symbol: str
                  ) -> tuple[Optional[Opportunity], Optional[str]]:
        is_spot = market == "spot"
        snap = spot_snapshot if is_spot else snapshot
        assert snap is not None
        ticker = snap["tickers"].get(symbol, {})
        book = snap["books"].get(symbol, {})
        bid = float(book.get("bidPrice", 0) or 0)
        ask = float(book.get("askPrice", 0) or 0)
        spread = (ask - bid) / ((ask + bid) / 2) if bid > 0 and ask > bid else 1.0
        views = benchmark_views.get(symbol) if not is_spot else None
        if views is None:
            try:
                if is_spot:
                    assert spot_client is not None
                    views = fetch_views(spot_client, symbol,
                                        klines_path="/api/v3/klines")
                else:
                    views = fetch_views(client, symbol)
            except BinanceError as exc:
                if exc.status in (418, 429, 451):
                    if is_spot:
                        # Spot banido/restrito não quebra Futuros.
                        return None, (f"Spot {symbol}: klines recusadas "
                                      f"(binance_http_{exc.status}), sem retry.")
                    raise
                return None, f"{symbol}: klines indisponíveis ({exc})."
            except Exception as exc:
                return None, f"{symbol}: klines indisponíveis ({exc})."
        if "1h" not in views or "4h" not in views:
            return None, None
        oi_change = long_short = taker = None
        funding = 0.0
        if not is_spot:
            premium = snapshot["premiums"].get(symbol, {})
            funding = float(premium.get("lastFundingRate", 0) or 0)
            if symbol in derivatives_symbols:
                oi_change, long_short, taker = derivatives_context(client, symbol)
        change = float(ticker.get("priceChangePercent", 0) or 0) / 100.0
        relative = change - benchmark_change.get("BTCUSDT", 0.0)
        opp = score_symbol(
            symbol=symbol, views=views, regime=regime,
            relative_strength=relative, funding_rate=funding,
            oi_change_pct=oi_change, long_short_ratio=long_short,
            taker_ratio=taker,
            quote_volume_24h=float(ticker.get("quoteVolume", 0) or 0),
            spread_pct=spread, market=market,
        )
        # Preço executável aproximado pelo book, não só fechamento do candle.
        if bid > 0 and ask > 0:
            opp.price = Decimal(str(ask if opp.side == "LONG" else bid))
        return opp, None

    opportunities: list[Opportunity] = []
    if max_workers > 1 and len(candidates) > 1:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(_evaluate, m, s): (m, s)
                       for m, s in candidates}
            try:
                for future in as_completed(futures):
                    opp, note = future.result()  # 418/429/451 Futuros propagam
                    if note:
                        notes.append(note)
                    if opp is not None:
                        opportunities.append(opp)
            except BaseException:
                for future in futures:
                    future.cancel()  # não insistir durante ban/erro fatal
                raise
    else:
        for market, symbol in candidates:
            opp, note = _evaluate(market, symbol)
            if note:
                notes.append(note)
            if opp is not None:
                opportunities.append(opp)
    opportunities.sort(key=lambda item: item.score, reverse=True)
    # Regras do mesmo snapshot: dimensionar sem refazer exchangeInfo.
    # Símbolo Spot não existe em Futuros, então a chave não colide.
    rules = dict(snapshot["rules"])
    if spot_snapshot is not None:
        for symbol in spot_symbols:
            if symbol in spot_snapshot["rules"]:
                rules[symbol] = spot_snapshot["rules"][symbol]
    return opportunities, notes, rules, counts


def print_scan(opportunities: list[Opportunity], notes: list[str], top: int = 10) -> None:
    lines = ["## Scanner do Escritório de Trade", ""]
    lines.extend(f"- {note}" for note in notes)
    lines.append("")
    for opp in opportunities[:top]:
        dept = ", ".join(f"{k} {v:.0f}" for k, v in opp.departments.items())
        lines.append(
            f"- **{opp.symbol} {opp.side} — score {opp.score:.1f}/100** "
            f"(mínimo {score_min_for(opp.symbol):.0f}) | {dept}"
        )
        lines.append(f"  - motivos: {'; '.join(opp.reasons)}")
        if opp.rejections:
            lines.append(f"  - penalidades/recusas: {'; '.join(opp.rejections)}")
        if opp.sized:
            s = opp.sized
            lines.append("  - dimensionamento: dentro das travas de risco (valores omitidos em log público)")
    text = "\n".join(lines)
    print(text)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


# -------------------------------------------------------------------- conta
def account_state(client: BinanceClient) -> dict[str, Any]:
    balances = client.signed_get("/fapi/v3/balance")
    usdt = next((b for b in balances if b.get("asset") == "USDT"), {})
    positions_raw = client.signed_get("/fapi/v3/positionRisk")
    positions = [p for p in positions_raw if dec(p.get("positionAmt")) != 0]
    open_orders = client.signed_get("/fapi/v1/openOrders")
    open_algo = client.signed_get("/fapi/v1/openAlgoOrders")
    return {
        "balance": dec(usdt.get("balance")),
        "available": dec(usdt.get("availableBalance")),
        "positions": positions,
        "open_orders": open_orders if isinstance(open_orders, list) else [],
        "open_algo_orders": open_algo if isinstance(open_algo, list) else [],
    }


def hedge_mode_enabled(client: BinanceClient) -> bool:
    """True se a conta está em Hedge Mode (robô recusa; usar One-way)."""
    dual = client.signed_get("/fapi/v1/positionSide/dual")
    return isinstance(dual, dict) and dual.get("dualSidePosition") in (True, "true")


def realized_today(client: BinanceClient, now: Optional[datetime] = None) -> Decimal:
    now = now or datetime.now(TZ_BR)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    total = Decimal("0")
    for income_type in ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE"):
        rows = client.signed_get("/fapi/v1/income", {
            "incomeType": income_type,
            "startTime": int(start.timestamp() * 1000),
            "endTime": int(now.timestamp() * 1000),
            "limit": 1000,
        })
        for row in rows if isinstance(rows, list) else []:
            if row.get("asset") == "USDT":
                total += dec(row.get("income"))
    return total


def run_check(client: BinanceClient) -> int:
    if not client.has_credentials:
        print("Secrets ainda não cadastrados: BINANCE_API_KEY e BINANCE_PRIVATE_KEY.")
        print("Nenhuma consulta à conta foi feita e nenhuma ordem foi enviada.")
        print("Trading continua DESLIGADO.")
        return 0
    client.sync_time()
    state = account_state(client)
    # Logs podem ser públicos: nunca imprimir saldo, margem, PnL ou IDs.
    print("Conta Futuros acessível com a chave cadastrada.")
    print(f"Posições abertas: {len(state['positions'])}")
    print(f"Ordens abertas: {len(state['open_orders'])} comuns, "
          f"{len(state['open_algo_orders'])} condicionais (stop/alvo).")
    realized = realized_today(client)
    print("Trava diária: " + ("ATINGIDA" if daily_loss_exceeded(realized) else "não atingida") + ".")
    print("Modo check é só leitura: nenhuma ordem foi enviada.")
    return 0


# ----------------------------------------------------------------- execução
def client_order_id(prefix: str, symbol: str,
                    now: Optional[datetime] = None) -> str:
    """ID determinístico por janela de 5 minutos (o ritmo do cron).

    Se o cron repetir a mesma execução dentro da janela, a Binance
    rejeita o clientOrderId duplicado e o robô consulta a ordem
    existente em vez de abrir outra. A trava principal continua sendo
    a conferência de posição/ordens abertas antes de entrar.
    """
    now = now or datetime.now(timezone.utc)
    bucket_dt = now.replace(minute=(now.minute // 5) * 5, second=0,
                            microsecond=0)
    bucket = bucket_dt.strftime("%Y%m%d%H%M")
    digest = hashlib.sha256(f"{prefix}:{symbol}:{bucket}".encode()).hexdigest()[:8]
    return f"etb-{prefix}-{bucket}-{digest}"[:36]


def query_order_by_client_id(client: BinanceClient, symbol: str, client_id: str) -> Optional[dict[str, Any]]:
    try:
        return client.signed_get("/fapi/v1/order", {"symbol": symbol, "origClientOrderId": client_id})
    except BinanceError as exc:
        if exc.code in {-2013, -2011}:
            return None
        raise


def query_algo_by_client_id(client: BinanceClient, client_id: str) -> Optional[dict[str, Any]]:
    try:
        return client.signed_get("/fapi/v1/algoOrder", {"clientAlgoId": client_id})
    except BinanceError as exc:
        if exc.code in {-2013, -2011, -5000}:
            return None
        raise


def place_market_entry(client: BinanceClient, opp: Opportunity, sized: SizedOrder) -> dict[str, Any]:
    side = "BUY" if opp.side == "LONG" else "SELL"
    cid = client_order_id("entry", opp.symbol)
    params = {
        "symbol": opp.symbol, "side": side, "type": "MARKET",
        "quantity": fmt_decimal(sized.quantity), "newClientOrderId": cid,
        "newOrderRespType": "RESULT",
    }
    try:
        return client.signed_write("POST", "/fapi/v1/order", params)
    except UncertainWriteError:
        found = query_order_by_client_id(client, opp.symbol, cid)
        if found:
            return found
        raise
    except BinanceError as exc:
        # Retry do cron na mesma janela: ID determinístico já existe.
        if "duplicate" in str(exc).lower():
            found = query_order_by_client_id(client, opp.symbol, cid)
            if found:
                return found
        raise


def place_protection(client: BinanceClient, opp: Opportunity, quantity: Decimal,
                     order_type: str, trigger: Decimal, prefix: str) -> dict[str, Any]:
    close_side = "SELL" if opp.side == "LONG" else "BUY"
    cid = client_order_id(prefix, opp.symbol)
    params = {
        "algoType": "CONDITIONAL", "symbol": opp.symbol, "side": close_side,
        "type": order_type, "quantity": fmt_decimal(quantity),
        "triggerPrice": fmt_decimal(trigger), "workingType": "MARK_PRICE",
        "reduceOnly": "true", "clientAlgoId": cid, "newOrderRespType": "RESULT",
    }
    try:
        return client.signed_write("POST", "/fapi/v1/algoOrder", params)
    except UncertainWriteError:
        found = query_algo_by_client_id(client, cid)
        if found:
            return found
        raise
    except BinanceError as exc:
        if "duplicate" in str(exc).lower():
            found = query_algo_by_client_id(client, cid)
            if found:
                return found
        raise


def cancel_algo(client: BinanceClient, symbol: str, algo: Optional[dict[str, Any]]) -> None:
    if not algo:
        return
    params: dict[str, Any] = {"symbol": symbol}
    if algo.get("algoId"):
        params["algoId"] = algo["algoId"]
    elif algo.get("clientAlgoId"):
        params["clientAlgoId"] = algo["clientAlgoId"]
    else:
        return
    try:
        client.signed_write("DELETE", "/fapi/v1/algoOrder", params)
    except Exception as exc:
        print(f"Aviso: não consegui cancelar ordem condicional: {exc}")


def close_position_market(client: BinanceClient, symbol: str, side: str, quantity: Decimal) -> None:
    close_side = "SELL" if side == "LONG" else "BUY"
    cid = client_order_id("emergency", symbol)
    params = {
        "symbol": symbol, "side": close_side, "type": "MARKET",
        "quantity": fmt_decimal(quantity), "reduceOnly": "true",
        "newClientOrderId": cid, "newOrderRespType": "RESULT",
    }
    try:
        client.signed_write("POST", "/fapi/v1/order", params)
    except UncertainWriteError:
        if not query_order_by_client_id(client, symbol, cid):
            raise


def execute_opportunity(client: BinanceClient, opp: Opportunity, rules: SymbolRules,
                        available: Decimal) -> dict[str, Any]:
    """Abre 1 posição com stop+alvo, ou recusa. Retorna outcome estruturado.

    Nunca imprime saldo/IDs. Se a proteção falhar, tenta fechar na hora
    e confirma pela conta; se nem fechar der, outcome urgente para
    intervenção manual (posição aberta sem proteção).
    """
    base: dict[str, Any] = {"symbol": opp.symbol, "side": opp.side,
                            "score": opp.score,
                            "score_min": score_min_for(opp.symbol)}
    stop_distance = max(opp.atr_value * Decimal("1.25"), opp.price * Decimal("0.0035"))
    sized, reasons = size_order(rules, opp.side, opp.price, stop_distance, available)
    opp.sized = sized
    if not sized:
        print(f"{opp.symbol}: recusado no dimensionamento — {'; '.join(reasons)}")
        return {**base, "outcome": "sizing_rejected", "reasons": reasons}
    # Modo hedge muda positionSide/reduceOnly: recusar em vez de improvisar.
    if hedge_mode_enabled(client):
        print("Conta em Hedge Mode: robô recusa operar. Use One-way Mode para este teste.")
        return {**base, "outcome": "hedge_mode_refused"}
    try:
        client.signed_write("POST", "/fapi/v1/marginType",
                            {"symbol": opp.symbol, "marginType": "ISOLATED"})
    except BinanceError as exc:
        if exc.code != -4046:  # -4046: já está no tipo pedido
            raise
    client.signed_write("POST", "/fapi/v1/leverage",
                        {"symbol": opp.symbol, "leverage": sized.leverage})
    entry = place_market_entry(client, opp, sized)
    executed = dec(entry.get("executedQty"))
    if executed <= 0:
        found = query_order_by_client_id(client, opp.symbol, str(entry.get("clientOrderId", "")))
        executed = dec((found or {}).get("executedQty"))
    if executed <= 0:
        raise BinanceError("Entrada sem quantidade executada confirmada; verificar conta manualmente.")
    # Stop/alvo recalculados da entrada real quando disponível.
    avg_price = dec(entry.get("avgPrice"))
    if avg_price > 0:
        distance = stop_distance
        if opp.side == "LONG":
            stop = round_to_tick(avg_price - distance, rules.tick_size, "down")
            target = round_to_tick(avg_price + distance * TAKE_PROFIT_R, rules.tick_size, "up")
        else:
            stop = round_to_tick(avg_price + distance, rules.tick_size, "up")
            target = round_to_tick(avg_price - distance * TAKE_PROFIT_R, rules.tick_size, "down")
    else:
        stop, target = sized.stop_price, sized.take_profit_price
    stop_order = target_order = None
    try:
        stop_order = place_protection(client, opp, executed, "STOP_MARKET", stop, "stop")
        target_order = place_protection(client, opp, executed, "TAKE_PROFIT_MARKET", target, "target")
    except Exception as exc:
        print(f"ERRO ao proteger posição ({type(exc).__name__}). Tentando fechar imediatamente.")
        cancel_algo(client, opp.symbol, stop_order)
        cancel_algo(client, opp.symbol, target_order)
        try:
            close_position_market(client, opp.symbol, opp.side, executed)
            state = account_state(client)
        except Exception:
            return {**base, "outcome": "protection_failed_position_open",
                    "urgent": True,
                    "message": "Proteção falhou e não deu para confirmar o "
                               "fechamento: verificar a conta manualmente já."}
        still_open = [p for p in state["positions"] if p.get("symbol") == opp.symbol]
        if still_open:
            return {**base, "outcome": "protection_failed_position_open",
                    "urgent": True,
                    "message": "Proteção falhou e a posição continua aberta: "
                               "intervenção manual urgente."}
        print("Posição fechada por segurança após falha de proteção.")
        return {**base, "outcome": "protection_failed_closed"}
    print(f"Operação aberta e protegida: {opp.symbol} {opp.side} (detalhes omitidos em log público).")
    return {**base, "outcome": "opened_protected",
            "quantity": fmt_decimal(executed),
            "notional_usdt": float(sized.notional),
            "leverage": sized.leverage,
            "margin_usdt": float(sized.margin),
            "estimated_risk_usdt": float(sized.estimated_risk),
            "stop_price": fmt_decimal(stop),
            "take_profit_price": fmt_decimal(target)}

def run_scan(client: BinanceClient, trading_enabled: bool) -> int:
    opportunities, notes = scan_market(client)
    if not opportunities:
        print_scan([], notes + ["Nenhuma oportunidade passou na análise profunda."])
        return 0
    snapshot_rules: dict[str, SymbolRules] = {}
    # Regras reais para dimensionar/recusar mesmo sem operar.
    try:
        snapshot_rules = fetch_market_snapshot(client)["rules"]
    except Exception:
        snapshot_rules = {}
    available = TEST_BANKROLL
    state: Optional[dict[str, Any]] = None
    if client.has_credentials:
        client.sync_time()
        state = account_state(client)
        available = state["available"]
    for opp in opportunities[:10]:
        rules = snapshot_rules.get(opp.symbol)
        if rules:
            distance = max(opp.atr_value * Decimal("1.25"), opp.price * Decimal("0.0035"))
            sized, reasons = size_order(rules, opp.side, opp.price, distance, available)
            opp.sized = sized
            if not sized:
                opp.rejections.extend(reasons)
    print_scan(opportunities, notes)
    best = opportunities[0]
    if not trading_enabled:
        print("Trading DESLIGADO: scanner apenas analisou. Nenhuma ordem foi enviada.")
        return 0
    if not client.has_credentials:
        print("Trading ligado na variável, mas secrets ausentes: nenhuma ordem foi enviada.")
        return 0
    assert state is not None
    if state["positions"] or state["open_orders"] or state["open_algo_orders"]:
        print("Já existe posição ou ordem aberta: uma posição por vez, nenhuma nova ordem.")
        return 0
    realized = realized_today(client)
    print("Trava diária verificada (valor omitido em log público).")
    if daily_loss_exceeded(realized):
        print("Trava diária atingida: robô parado pelo resto do dia.")
        return 0
    if best.score < score_min_for(best.symbol):
        print(f"Melhor score {best.score:.1f} abaixo do mínimo {score_min_for(best.symbol):.0f}: sem operação.")
        return 0
    rules = snapshot_rules.get(best.symbol)
    if not rules:
        print("Regras do símbolo indisponíveis: sem operação.")
        return 0
    execute_opportunity(client, best, rules, available)
    return 0


# ----------------------------------------------------------------- backtest
def backtest_symbol(client: BinanceClient, symbol: str, limit: int = 1000) -> dict[str, Any]:
    """Walk-forward simples: sinal só com passado, entrada no candle seguinte.

    Não otimiza parâmetros; serve para detectar estratégia quebrada, não para
    prometer resultado. Custos estimados incluídos em cada operação.
    """
    raw = client.public_get("/fapi/v1/klines", {"symbol": symbol, "interval": "1h", "limit": limit})
    candles = parse_klines(raw)
    trades: list[float] = []
    i = 120
    while i < len(candles) - 2:
        window = candles[max(0, i - 220):i + 1]
        view = analyze_timeframe("1h", window + [window[-1]])  # último = fechado
        if not view:
            i += 1
            continue
        direction = view.trend * 0.55 + view.momentum * 0.25 + view.structure * 0.20
        if abs(direction) < 0.42 or view.atr_pct < 0.0015 or view.atr_pct > 0.045:
            i += 1
            continue
        side = 1 if direction > 0 else -1
        entry = candles[i + 1].open
        atr_value = view.atr_pct * view.last_close
        stop_dist = max(1.25 * atr_value, entry * 0.0035)
        stop = entry - side * stop_dist
        target = entry + side * stop_dist * float(TAKE_PROFIT_R)
        result_r = None
        exit_index = min(i + 72, len(candles) - 1)
        for j in range(i + 1, exit_index + 1):
            candle = candles[j]
            hit_stop = candle.low <= stop if side > 0 else candle.high >= stop
            hit_target = candle.high >= target if side > 0 else candle.low <= target
            if hit_stop and hit_target:
                result_r = -1.0  # conservador: stop primeiro
                exit_index = j
                break
            if hit_stop:
                result_r = -1.0
                exit_index = j
                break
            if hit_target:
                result_r = float(TAKE_PROFIT_R)
                exit_index = j
                break
        if result_r is None:
            result_r = side * (candles[exit_index].close - entry) / stop_dist
        cost_r = float(ROUND_TRIP_COST_RATE) * entry / stop_dist
        trades.append(result_r - cost_r)
        i = exit_index + 1
    wins = [t for t in trades if t > 0]
    losses = [t for t in trades if t <= 0]
    equity = peak = max_dd = 0.0
    for trade in trades:
        equity += trade
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    return {
        "symbol": symbol, "candles": len(candles), "trades": len(trades),
        "win_rate_pct": round(100 * len(wins) / len(trades), 1) if trades else 0.0,
        "total_R": round(sum(trades), 2),
        "avg_R": round(statistics.fmean(trades), 3) if trades else 0.0,
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else None,
        "max_drawdown_R": round(max_dd, 2),
    }


def run_backtest(client: BinanceClient, symbols: list[str]) -> int:
    print("Backtest walk-forward 1h (sem otimização, com custos estimados).")
    print("Resultado passado não garante resultado futuro.")
    for symbol in symbols:
        try:
            result = backtest_symbol(client, symbol)
            print(json.dumps(result, ensure_ascii=False))
        except Exception as exc:
            print(f"{symbol}: backtest indisponível ({exc})")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Escritório de Trade — Binance USDⓈ-M")
    parser.add_argument("mode", choices=["check", "scan", "backtest"], nargs="?", default="scan")
    parser.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT",
                        help="Símbolos do backtest, separados por vírgula")
    args = parser.parse_args(argv)
    client = BinanceClient(
        api_key=os.environ.get("BINANCE_API_KEY", ""),
        private_key_pem=os.environ.get("BINANCE_PRIVATE_KEY", ""),
    )
    trading_enabled = os.environ.get("TRADING_ENABLED", "false") == "true"
    print(f"Modo: {args.mode} | Trading: {'LIGADO' if trading_enabled else 'DESLIGADO'} | "
          f"Secrets: {'presentes' if client.has_credentials else 'ausentes'}")
    try:
        if args.mode == "check":
            return run_check(client)
        if args.mode == "backtest":
            return run_backtest(client, [s.strip().upper() for s in args.symbols.split(",") if s.strip()])
        return run_scan(client, trading_enabled)
    except BinanceError as exc:
        print(f"Erro controlado: {exc}", file=sys.stderr)
        if exc.status in (429, 418):
            print("HTTP 429/418 = limite de pedidos/ban temporário do IP deste "
                  "servidor (IP compartilhado pode já vir bloqueado). O robô "
                  "aguarda o backoff antes de tentar de novo; não force "
                  "execuções seguidas.", file=sys.stderr)
        if exc.status == 451:
            print("HTTP 451 = a Binance recusou o IP/localização deste servidor. "
                  "Isso pode acontecer em runners do GitHub. Não use VPN/proxy para "
                  "burlar restrição; será preciso um executor em região permitida.",
                  file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
