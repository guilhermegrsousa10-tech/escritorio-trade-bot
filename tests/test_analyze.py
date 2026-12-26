"""Testes do endpoint público GET /api/analyze (Binance mockada)."""
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))

import bot  # noqa: E402
import analyze  # noqa: E402


def _opp(symbol="SOLUSDT", side="LONG", score=80.0, **kw):
    base = dict(
        symbol=symbol, side=side, score=score,
        price=Decimal("150.25"), atr_value=Decimal("1.5"),
        departments={"Tendência": 20.0}, reasons=["1h tendência +0.80"],
        rejections=[], funding_rate=0.0001,
        quote_volume_24h=500_000_000.0, spread_pct=0.0001,
        stretched_atr=1.2, rsi_1h=58.0, atr_pct_1h=0.01,
        timeframe_conflict=False,
    )
    base.update(kw)
    return bot.Opportunity(**base)


class TestAnalyzeEndpoint(unittest.TestCase):
    def test_valid_symbols_return_deep_analysis_in_order(self):
        calls = []

        def fake(symbols):
            calls.append(list(symbols))
            # Devolve fora de ordem de propósito: endpoint reordena.
            return ([_opp("XRPUSDT", "SHORT", 61.0), _opp()],
                    ["Regime BTC/ETH: +0.50"],
                    {"requested": 2, "deep_analyzed": 2})

        status, payload = analyze.run_analyze_endpoint(
            "SOLUSDT,XRPUSDT", analyze_fn=fake, cache={})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["trading_enabled"])
        self.assertEqual([r["symbol"] for r in payload["results"]],
                         ["SOLUSDT", "XRPUSDT"])
        sol = payload["results"][0]
        self.assertEqual(sol["side"], "LONG")
        self.assertEqual(sol["score"], 80.0)
        self.assertEqual(sol["score_min_signal"], 75.0)
        self.assertEqual(sol["current_price"], "150.25")
        self.assertEqual(sol["hard_rejections"], [])
        self.assertEqual(calls, [["SOLUSDT", "XRPUSDT"]])

    def test_missing_symbol_gets_error_entry(self):
        def fake(symbols):
            return ([_opp()], ["FAKEUSDT: não é perpétuo USDT"],
                    {"requested": 2, "deep_analyzed": 1})

        _status, payload = analyze.run_analyze_endpoint(
            "SOLUSDT,FAKEUSDT", analyze_fn=fake, cache={})
        self.assertIn("error", payload["results"][1])

    def test_hard_rejections_flagged(self):
        def fake(symbols):
            return ([_opp(score=95.0, stretched_atr=4.2, rsi_1h=85.0)],
                    [], {"requested": 1, "deep_analyzed": 1})

        _status, payload = analyze.run_analyze_endpoint(
            "SOLUSDT", analyze_fn=fake, cache={})
        hard = payload["results"][0]["hard_rejections"]
        self.assertTrue(any("esticado" in h for h in hard))
        self.assertTrue(any("RSI" in h for h in hard))

    def test_invalid_and_too_many_rejected_without_fetch(self):
        def fake(symbols):  # pragma: no cover
            raise AssertionError("não deveria chamar a Binance")

        for raw in (None, "", "SOL", "SOL-BTC", "SOLUSDT;DROP"):
            status, payload = analyze.run_analyze_endpoint(
                raw, analyze_fn=fake, cache={})
            self.assertEqual(status, 400, raw)
            self.assertEqual(payload["outcome"], "invalid_symbols")
        raw = ",".join(f"COIN{i}USDT" for i in range(11))
        status, _payload = analyze.run_analyze_endpoint(
            raw, analyze_fn=fake, cache={})
        self.assertEqual(status, 400)

    def test_lowercase_and_duplicates_normalized(self):
        status, payload = analyze.run_analyze_endpoint(
            "solusdt,SOLUSDT",
            analyze_fn=lambda s: ([_opp()], [], {"requested": 1}),
            cache={})
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["results"]), 1)

    def test_cache_4min_per_symbol_set(self):
        calls = []
        now = [1000.0]

        def fake(symbols):
            calls.append(list(symbols))
            return ([_opp()], [], {"requested": 1})

        cache = {}
        analyze.run_analyze_endpoint("SOLUSDT", analyze_fn=fake,
                                     clock=lambda: now[0], cache=cache)
        now[0] += 200
        _s, payload = analyze.run_analyze_endpoint(
            "SOLUSDT", analyze_fn=fake, clock=lambda: now[0], cache=cache)
        self.assertTrue(payload["cached"])
        self.assertEqual(len(calls), 1)
        # Conjunto diferente não usa o cache do outro.
        analyze.run_analyze_endpoint("XRPUSDT", analyze_fn=fake,
                                     clock=lambda: now[0], cache=cache)
        self.assertEqual(len(calls), 2)
        now[0] += 41  # 241s do primeiro: expirou
        _s, payload = analyze.run_analyze_endpoint(
            "SOLUSDT", analyze_fn=fake, clock=lambda: now[0], cache=cache)
        self.assertFalse(payload["cached"])
        self.assertEqual(len(calls), 3)

    def test_418_no_retry_and_cached(self):
        calls = []

        def fake(symbols):
            calls.append(list(symbols))
            raise bot.BinanceError("ban", None, 418,
                                   retry_after_seconds=900)

        cache = {}
        status, payload = analyze.run_analyze_endpoint(
            "SOLUSDT", analyze_fn=fake, cache=cache)
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["outcome"], "binance_http_418")
        self.assertEqual(payload["retry_after_seconds"], 900)
        _s, payload = analyze.run_analyze_endpoint(
            "SOLUSDT", analyze_fn=fake, cache=cache)
        self.assertTrue(payload["cached"])
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
