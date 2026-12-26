"""Testes do endpoint público de sinal manual (api/signal.py).

Binance sempre mockada: o scan é injetado. Nenhuma ordem, nenhum secret.
"""
import importlib.util
import json
import pathlib
import unittest
from decimal import Decimal

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


signal = _load("vercel_signal", "api/signal.py")
bot = signal.bot

NOW = 1767225600.0  # epoch fixo p/ signal_id determinístico


def _rules(symbol="SOLUSDT", min_notional="5", tick="0.01", step="0.01"):
    return bot.SymbolRules(
        symbol=symbol, status="TRADING", contract_type="PERPETUAL",
        quote_asset="USDT", margin_asset="USDT",
        tick_size=Decimal(tick), step_size=Decimal(step),
        min_qty=Decimal(step), max_qty=Decimal("100000"),
        min_notional=Decimal(min_notional),
    )


def _opp(symbol="SOLUSDT", side="LONG", score=80.0, **overrides):
    fields = dict(
        symbol=symbol, side=side, score=score,
        price=Decimal("100"), atr_value=Decimal("0.5"),
        reasons=["1h tendência +0.80, RSI 60, ATR 1.00%",
                 "funding +0.010%"],
        rejections=[], funding_rate=0.0001,
        stretched_atr=1.2, rsi_1h=60.0, atr_pct_1h=0.005,
        timeframe_conflict=False,
    )
    fields.update(overrides)
    return bot.Opportunity(**fields)


def _endpoint(opps, rules=None, cache=None):
    rules = rules if rules is not None else {o.symbol: _rules(o.symbol)
                                             for o in opps}
    return signal.run_signal_endpoint(
        scan_fn=lambda: (opps, ["517 contratos triados."], rules),
        clock=lambda: 1000.0, wall_clock=lambda: NOW,
        cache=cache if cache is not None else {})


class SignalDecisionTests(unittest.TestCase):
    def test_sem_sinal_abaixo_do_corte_75(self):
        status, payload = _endpoint([_opp(score=74.9)])
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["signal"])
        self.assertEqual(payload["best"]["symbol"], "SOLUSDT")
        self.assertIn("abaixo do corte", payload["reason"])

    def test_btc_precisa_82(self):
        _status, payload = _endpoint(
            [_opp("BTCUSDT", score=81.0, price=Decimal("100000"),
                  atr_value=Decimal("800"))],
            rules={"BTCUSDT": _rules("BTCUSDT", min_notional="50",
                                     tick="0.1", step="0.001")})
        self.assertIsNone(payload["signal"])

    def test_sinal_completo_valido(self):
        _status, payload = _endpoint([_opp()])
        sig = payload["signal"]
        self.assertIsNotNone(sig, payload["reason"])
        self.assertEqual(sig["symbol"], "SOLUSDT")
        self.assertEqual(sig["side"], "LONG")
        self.assertTrue(sig["signal_id"].startswith("SOLUSDT-LONG-"))
        self.assertEqual(sig["entry"]["type"], "market")
        self.assertEqual(sig["entry"]["valid_minutes"], 10)
        stop = Decimal(sig["stop_loss"])
        target = Decimal(sig["take_profit"])
        price = Decimal(sig["current_price"])
        self.assertLess(stop, price)
        self.assertGreater(target, price)
        self.assertGreaterEqual(sig["reward_risk"], 4.5)
        self.assertEqual(sig["rr"], 5)
        self.assertEqual(sig["risk_pct"], 1)
        self.assertEqual(sig["risk_cap_usdt"], 0.05)
        self.assertLessEqual(sig["leverage"], 5)
        self.assertEqual(sig["margin_mode"], "isolated")
        self.assertLessEqual(sig["estimated_risk_usdt"], 0.05)
        self.assertGreaterEqual(sig["notional_usdt"], 5)
        self.assertGreater(Decimal(sig["quantity"]), 0)
        self.assertTrue(sig["reasons"])
        self.assertTrue(sig["warnings"])
        self.assertFalse(payload["trading_enabled"])
        dumped = json.dumps(payload).lower()
        for forbidden in ("api_key", "private", "signature", "run_token"):
            self.assertNotIn(forbidden, dumped)

    def test_rejeicao_dura_bloqueia_mesmo_score_alto(self):
        cases = [
            {"stretched_atr": 4.2},                       # esticado > 3 ATR
            {"rsi_1h": 80.0},                             # RSI extremo long
            {"funding_rate": -0.00312},                   # funding extremo
            {"atr_pct_1h": 0.06},                         # volatilidade anormal
            {"timeframe_conflict": True},                 # TFs em conflito
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                _status, payload = _endpoint([_opp(score=95.0, **overrides)])
                self.assertIsNone(payload["signal"])
                self.assertTrue(payload["best"]["hard_rejections"])
        # SHORT com RSI muito baixo também bloqueia.
        _status, payload = _endpoint(
            [_opp(side="SHORT", score=95.0, rsi_1h=18.0)])
        self.assertIsNone(payload["signal"])

    def test_btc_min_notional_impede_risco_1pct_signal_null(self):
        # BTC score alto, mas notional mínimo 50 USDT => risco no stop
        # passaria de 0,05 USDT; teto não se fura, sinal null.
        _status, payload = _endpoint(
            [_opp("BTCUSDT", score=90.0, price=Decimal("100000"),
                  atr_value=Decimal("500"), atr_pct_1h=0.005)],
            rules={"BTCUSDT": _rules("BTCUSDT", min_notional="50",
                                     tick="0.1", step="0.001")})
        self.assertIsNone(payload["signal"])
        self.assertIn("dimensionamento", payload["reason"])

    def test_dimensionamento_recusa_vira_signal_null(self):
        # ATR gigante -> stop longe -> risco mínimo estoura o teto.
        _status, payload = _endpoint(
            [_opp(score=90.0, atr_value=Decimal("20"),
                  atr_pct_1h=0.04)])
        self.assertIsNone(payload["signal"])
        self.assertIn("dimensionamento", payload["reason"])


class SignalCacheAndErrorTests(unittest.TestCase):
    def test_cache_nao_rechama_binance(self):
        calls = []
        cache = {}
        times = iter([1000.0, 1000.0, 1000.0, 1000.0, 1100.0])

        def fake_scan():
            calls.append(1)
            return [_opp()], ["nota"], {"SOLUSDT": _rules()}

        first = signal.run_signal_endpoint(
            scan_fn=fake_scan, clock=lambda: next(times),
            wall_clock=lambda: NOW, cache=cache)[1]
        second = signal.run_signal_endpoint(
            scan_fn=fake_scan, clock=lambda: next(times),
            wall_clock=lambda: NOW, cache=cache)[1]
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(second["cache_age_seconds"], 100.0)
        self.assertEqual(len(calls), 1)  # segunda veio do cache

    def test_418_sem_retry_e_cacheado(self):
        calls = []
        cache = {}

        def fake_scan():
            calls.append(1)
            raise bot.BinanceError(
                "ban", code=-1003, status=418, retry_after_seconds=900,
                banned_until="2026-12-27T03:38:00+00:00")

        _s, payload = signal.run_signal_endpoint(
            scan_fn=fake_scan, clock=lambda: 1000.0,
            wall_clock=lambda: NOW, cache=cache)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["outcome"], "binance_http_418")
        self.assertIsNone(payload["signal"])
        self.assertEqual(payload["retry_after_seconds"], 900)
        # Chamada repetida dentro do TTL não martela a Binance.
        _s, again = signal.run_signal_endpoint(
            scan_fn=fake_scan, clock=lambda: 1060.0,
            wall_clock=lambda: NOW, cache=cache)
        self.assertTrue(again["cached"])
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()


class SpotSignalTests(unittest.TestCase):
    def test_sinal_spot_long_sem_alavancagem(self):
        _status, payload = _endpoint(
            [_opp("XYZUSDT", score=85.0, market="spot")],
            rules={"XYZUSDT": _rules("XYZUSDT")})
        sig = payload["signal"]
        self.assertIsNotNone(sig, payload["reason"])
        self.assertEqual(sig["market"], "spot")
        self.assertEqual(sig["side"], "LONG")
        self.assertEqual(sig["leverage"], 1)
        self.assertEqual(sig["margin_mode"], "spot")
        self.assertAlmostEqual(sig["margin_usdt"], sig["notional_usdt"])
        self.assertLessEqual(sig["notional_usdt"], 5)
        self.assertLessEqual(sig["estimated_risk_usdt"], 0.05)
        self.assertEqual(payload["best"]["market"], "spot")

    def test_spot_short_nao_vira_sinal(self):
        _status, payload = _endpoint(
            [_opp("XYZUSDT", side="SHORT", score=90.0, market="spot")],
            rules={"XYZUSDT": _rules("XYZUSDT")})
        self.assertIsNone(payload["signal"])
        self.assertIn("Spot só sinal LONG", payload["reason"])


def _klines(limit):
    rows, price = [], 100.0
    for i in range(limit):
        price *= 1.001
        rows.append([i, str(price), str(price * 1.001),
                     str(price * 0.999), str(price), "10",
                     i, "1000000", 1, "5", "500000", "0"])
    return rows


class _FakeFutures:
    def public_get(self, path, params=None):
        params = params or {}
        symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
        if path == "/fapi/v1/exchangeInfo":
            return {"symbols": [{
                "symbol": s, "status": "TRADING",
                "contractType": "PERPETUAL", "quoteAsset": "USDT",
                "marginAsset": "USDT", "filters": []} for s in symbols]}
        if path == "/fapi/v1/ticker/24hr":
            return [{"symbol": s, "quoteVolume": "50000000",
                     "priceChangePercent": "2.0"} for s in symbols]
        if path == "/fapi/v1/premiumIndex":
            return [{"symbol": s, "lastFundingRate": "0.0001"}
                    for s in symbols]
        if path == "/fapi/v1/ticker/bookTicker":
            return [{"symbol": s, "bidPrice": "100", "askPrice": "100.01"}
                    for s in symbols]
        if path == "/fapi/v1/klines":
            return _klines(int(params["limit"]))
        if "openInterestHist" in path:
            return [{"sumOpenInterestValue": "100"},
                    {"sumOpenInterestValue": "110"}]
        if "globalLongShort" in path:
            return [{"longShortRatio": "1.2"}]
        if "takerlongshort" in path:
            return [{"buySellRatio": "1.1"}]
        raise AssertionError(path)


class _FakeSpot:
    def public_get(self, path, params=None):
        params = params or {}
        raw = [
            {"symbol": "XYZUSDT", "baseAsset": "XYZ", "quoteAsset": "USDT",
             "status": "TRADING", "isSpotTradingAllowed": True, "filters": []},
            {"symbol": "SOLUSDT", "baseAsset": "SOL", "quoteAsset": "USDT",
             "status": "TRADING", "isSpotTradingAllowed": True, "filters": []},
            {"symbol": "USDCUSDT", "baseAsset": "USDC", "quoteAsset": "USDT",
             "status": "TRADING", "isSpotTradingAllowed": True, "filters": []},
        ]
        if path == "/api/v3/exchangeInfo":
            return {"symbols": raw}
        if path == "/api/v3/ticker/24hr":
            return [{"symbol": r["symbol"], "quoteVolume": "50000000",
                     "priceChangePercent": "3.0"} for r in raw]
        if path == "/api/v3/ticker/bookTicker":
            return [{"symbol": r["symbol"], "bidPrice": "100",
                     "askPrice": "100.01"} for r in raw]
        if path == "/api/v3/klines":
            return _klines(int(params["limit"]))
        raise AssertionError(path)


class CombinedScanTests(unittest.TestCase):
    def test_scan_combinado_counts_e_spot_so_sem_futuros(self):
        opps, _notes, _rules, counts = bot.scan_all_markets_with_rules(
            _FakeFutures(), _FakeSpot(), deep_limit=16,
            derivatives_limit=6, max_workers=8)
        self.assertEqual(counts["futures_pairs_triaged"], 3)
        # XYZ entra; SOL já tem Futuros e USDC é stable: fora.
        self.assertEqual(counts["spot_only_pairs_triaged"], 1)
        self.assertEqual(counts["spot_status"], "ok")
        self.assertEqual(counts["spot_deep"], 1)
        markets = {(o.symbol, o.market) for o in opps}
        self.assertIn(("XYZUSDT", "spot"), markets)
        self.assertIn(("SOLUSDT", "futures"), markets)

    def test_spot_indisponivel_nao_quebra_futuros(self):
        class BrokenSpot:
            def public_get(self, path, params=None):
                raise bot.BinanceError("restrito", status=451)

        opps, _notes, _rules, counts = bot.scan_all_markets_with_rules(
            _FakeFutures(), BrokenSpot(), deep_limit=16,
            derivatives_limit=6, max_workers=8)
        self.assertTrue(opps)
        self.assertTrue(all(o.market == "futures" for o in opps))
        self.assertEqual(counts["spot_status"], "unavailable")
        self.assertEqual(counts["spot_error"], "binance_http_451")
        self.assertEqual(counts["spot_only_pairs_triaged"], 0)
