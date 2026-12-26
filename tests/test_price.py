"""Testes do endpoint público GET /api/price (Binance mockada)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))

import bot  # noqa: E402
import price  # noqa: E402


class TestPriceEndpoint(unittest.TestCase):
    def test_valid_symbols_return_prices(self):
        calls = []

        def fetch(symbols):
            calls.append(list(symbols))
            return {"ETHUSDT": "1586.39", "BTCUSDT": "97000.10"}

        status, payload = price.run_price_endpoint(
            "ETHUSDT,BTCUSDT", fetch_fn=fetch, cache={})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["prices"],
                         {"ETHUSDT": "1586.39", "BTCUSDT": "97000.10"})
        self.assertFalse(payload["trading_enabled"])
        self.assertEqual(calls, [["ETHUSDT", "BTCUSDT"]])

    def test_lowercase_and_duplicates_normalized(self):
        status, payload = price.run_price_endpoint(
            "ethusdt,ETHUSDT", fetch_fn=lambda s: {"ETHUSDT": "1"},
            cache={})
        self.assertEqual(status, 200)
        self.assertEqual(payload["prices"], {"ETHUSDT": "1"})

    def test_invalid_symbol_rejected_without_fetch(self):
        def fetch(symbols):  # pragma: no cover - não pode ser chamado
            raise AssertionError("não deveria chamar a Binance")

        for raw in (None, "", "ETH", "ETH-BTC", "ETHUSDT;DROP",
                    "AUSDT", "TOOLONGSYMBOLNAMEXXXXUSDT"):
            status, payload = price.run_price_endpoint(
                raw, fetch_fn=fetch, cache={})
            self.assertEqual(status, 400, raw)
            self.assertEqual(payload["outcome"], "invalid_symbols")

    def test_more_than_five_rejected(self):
        raw = ",".join(f"COIN{i}USDT" for i in range(6))
        status, payload = price.run_price_endpoint(
            raw, fetch_fn=lambda s: {}, cache={})
        self.assertEqual(status, 400)
        self.assertEqual(payload["outcome"], "invalid_symbols")

    def test_cache_30s_does_not_refetch(self):
        calls = []
        now = [1000.0]

        def fetch(symbols):
            calls.append(list(symbols))
            return {"ETHUSDT": "1586.39"}

        cache = {}
        price.run_price_endpoint("ETHUSDT", fetch_fn=fetch,
                                 clock=lambda: now[0], cache=cache)
        now[0] += 20
        _status, payload = price.run_price_endpoint(
            "ETHUSDT", fetch_fn=fetch, clock=lambda: now[0], cache=cache)
        self.assertTrue(payload["cached"])
        self.assertEqual(len(calls), 1)
        now[0] += 11  # 31s: cache expirou
        _status, payload = price.run_price_endpoint(
            "ETHUSDT", fetch_fn=fetch, clock=lambda: now[0], cache=cache)
        self.assertFalse(payload["cached"])
        self.assertEqual(len(calls), 2)

    def test_418_no_retry_and_cached(self):
        calls = []

        def fetch(symbols):
            calls.append(list(symbols))
            raise bot.BinanceError("ban", None, 418,
                                   retry_after_seconds=900,
                                   banned_until="2026-12-27T00:38:00Z")

        cache = {}
        status, payload = price.run_price_endpoint(
            "ETHUSDT", fetch_fn=fetch, cache=cache)
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["outcome"], "binance_http_418")
        self.assertEqual(payload["retry_after_seconds"], 900)
        _status, payload = price.run_price_endpoint(
            "ETHUSDT", fetch_fn=fetch, cache=cache)
        self.assertTrue(payload["cached"])
        self.assertEqual(len(calls), 1)  # sem retry, nem na 2ª chamada


if __name__ == "__main__":
    unittest.main()
