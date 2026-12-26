"""Testes das Vercel Functions (api/) com a Binance mockada.

Nenhum teste chama a Binance de verdade: o fetch é sempre injetado.
"""
import importlib.util
import json
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


binance_test = _load("vercel_binance_test", "api/binance_test.py")
health = _load("vercel_health", "api/health.py")
scan = _load("vercel_scan", "api/scan.py")
bot = scan.bot


class BinanceTestLogicTests(unittest.TestCase):
    def test_503_sem_run_token_e_nao_chama_binance(self):
        calls = []
        status, payload = binance_test.run_binance_test(
            "qualquer", "", fetch_fn=lambda: calls.append(1) or (200, 1))
        self.assertEqual(status, 503)
        self.assertEqual(payload["outcome"], "run_token_not_configured")
        self.assertEqual(calls, [])

    def test_401_token_errado_e_nao_chama_binance(self):
        calls = []
        status, payload = binance_test.run_binance_test(
            "errado", "segredo-de-teste",
            fetch_fn=lambda: calls.append(1) or (200, 1))
        self.assertEqual(status, 401)
        self.assertEqual(payload["outcome"], "unauthorized")
        self.assertEqual(calls, [])

    def test_200_mock_uma_chamada_com_server_time(self):
        calls = []

        def fake_fetch():
            calls.append(1)
            return 200, 1767225600000

        status, payload = binance_test.run_binance_test(
            "segredo-de-teste", "segredo-de-teste", fetch_fn=fake_fetch)
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "status_http": 200,
                                   "outcome": "ok",
                                   "server_time": 1767225600000})
        self.assertEqual(len(calls), 1)  # exatamente uma requisição

    def test_418_mock_sem_retry_e_sem_vazar_detalhe(self):
        calls = []

        def fake_fetch():
            calls.append(1)
            return 418, None

        status, payload = binance_test.run_binance_test(
            "segredo-de-teste", "segredo-de-teste", fetch_fn=fake_fetch)
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": False, "status_http": 418,
                                   "outcome": "binance_http_418"})
        self.assertEqual(len(calls), 1)  # sem retry durante ban

    def test_erro_de_rede_vira_outcome_redigido(self):
        def fake_fetch():
            raise TimeoutError("detalhe interno nao vaza")

        status, payload = binance_test.run_binance_test(
            "segredo-de-teste", "segredo-de-teste", fetch_fn=fake_fetch)
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertIsNone(payload["status_http"])
        self.assertEqual(payload["outcome"], "network_error_TimeoutError")
        self.assertNotIn("detalhe", json.dumps(payload))


def _fake_opportunity(symbol="SOLUSDT", score=80.0):
    from decimal import Decimal
    return bot.Opportunity(
        symbol=symbol, side="LONG", score=score,
        price=Decimal("100"), atr_value=Decimal("1"),
        reasons=["1h tendência +0.80, RSI 60, ATR 1.00%", "funding +0.010%"],
        rejections=["spread alto (0.100%, -8)"],
    )


class ScanEndpointTests(unittest.TestCase):
    def test_503_sem_run_token_e_nao_chama_binance(self):
        calls = []
        status, payload = scan.run_scan_endpoint(
            "qualquer", "", scan_fn=lambda: calls.append(1))
        self.assertEqual(status, 503)
        self.assertEqual(payload["outcome"], "run_token_not_configured")
        self.assertFalse(payload["trading_enabled"])
        self.assertEqual(calls, [])

    def test_401_token_errado_e_nao_chama_binance(self):
        calls = []
        status, payload = scan.run_scan_endpoint(
            "errado", "segredo-de-teste",
            scan_fn=lambda: calls.append(1))
        self.assertEqual(status, 401)
        self.assertEqual(payload["outcome"], "unauthorized")
        self.assertEqual(calls, [])

    def test_scan_ok_mock_json_redigido_sem_trading(self):
        opps = [_fake_opportunity(), _fake_opportunity("BTCUSDT", 75.0)]
        status, payload = scan.run_scan_endpoint(
            "segredo-de-teste", "segredo-de-teste",
            scan_fn=lambda: (opps, ["nota de triagem"]))
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["trading_enabled"])
        self.assertEqual(payload["best"]["symbol"], "SOLUSDT")
        self.assertEqual(payload["top"][0]["side"], "LONG")
        self.assertEqual(payload["rejections_counted"], {"spread alto": 2})
        dumped = json.dumps(payload)
        for forbidden in ("segredo", "api_key", "private", "balance",
                          "saldo", "signature"):
            self.assertNotIn(forbidden, dumped.lower())

    def test_418_mock_sem_retry_com_backoff(self):
        calls = []

        def fake_scan():
            calls.append(1)
            raise bot.BinanceError(
                "ban", code=-1003, status=418,
                retry_after_seconds=900,
                banned_until="2026-12-27T03:38:00+00:00")

        status, payload = scan.run_scan_endpoint(
            "segredo-de-teste", "segredo-de-teste", scan_fn=fake_scan)
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["outcome"], "binance_http_418")
        self.assertEqual(payload["retry_after_seconds"], 900)
        self.assertEqual(payload["banned_until"], "2026-12-27T03:38:00+00:00")
        self.assertEqual(len(calls), 1)  # sem retry durante ban


class ParallelScanMarketTests(unittest.TestCase):
    """scan_market paralelo com cliente falso: nenhuma chamada real."""

    def test_paralelo_reusa_btc_eth_e_conta_chamadas(self):
        import threading
        symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
        calls = []
        lock = threading.Lock()

        def klines(limit):
            rows = []
            price = 100.0
            for i in range(limit):
                price *= 1.001
                rows.append([i, str(price), str(price * 1.001),
                             str(price * 0.999), str(price), "10",
                             i, "1000000", 1, "5", "500000", "0"])
            return rows

        class FakeClient:
            def public_get(self, path, params=None):
                params = params or {}
                with lock:
                    calls.append((path, params.get("symbol")))
                if path == "/fapi/v1/exchangeInfo":
                    return {"symbols": [{
                        "symbol": s, "status": "TRADING",
                        "contractType": "PERPETUAL", "quoteAsset": "USDT",
                        "marginAsset": "USDT", "filters": [],
                    } for s in symbols]}
                if path == "/fapi/v1/ticker/24hr":
                    return [{"symbol": s, "quoteVolume": "50000000",
                             "priceChangePercent": "2.0"} for s in symbols]
                if path == "/fapi/v1/premiumIndex":
                    return [{"symbol": s, "lastFundingRate": "0.0001"}
                            for s in symbols]
                if path == "/fapi/v1/ticker/bookTicker":
                    return [{"symbol": s, "bidPrice": "100",
                             "askPrice": "100.01"} for s in symbols]
                if path == "/fapi/v1/klines":
                    return klines(int(params["limit"]))
                if "openInterestHist" in path:
                    return [{"sumOpenInterestValue": "100"},
                            {"sumOpenInterestValue": "110"}]
                if "globalLongShort" in path:
                    return [{"longShortRatio": "1.2"}]
                if "takerlongshort" in path:
                    return [{"buySellRatio": "1.1"}]
                raise AssertionError(path)

        opps, notes = bot.scan_market(
            FakeClient(), deep_limit=12, derivatives_limit=6, max_workers=8)
        self.assertEqual({o.symbol for o in opps}, set(symbols))
        kline_calls = [c for c in calls if c[0] == "/fapi/v1/klines"]
        # 3 símbolos x 3 timeframes, sem repetir BTC/ETH do regime.
        self.assertEqual(len(kline_calls), 9)
        # Snapshot 4 + klines 9 + derivativos 3x3 = 22 chamadas no total.
        self.assertEqual(len(calls), 22)


class VercelConfigTests(unittest.TestCase):
    def test_vercel_json_sin1_e_duracao_conservadora(self):
        config = json.loads((ROOT / "vercel.json").read_text())
        self.assertEqual(config["regions"], ["sin1"])  # nunca iad1/US
        self.assertIsNone(config["framework"])  # preset Other: api/ vira função
        # Teto de segurança 60s (Hobby permite até 300s); meta é poucos s.
        self.assertEqual(config["functions"]["api/*.py"]["maxDuration"], 60)
        # bot.py precisa ir no bundle da função de scan.
        self.assertNotIn("bot.py",
                         config["functions"]["api/*.py"]["excludeFiles"])

    def test_handlers_existem_no_padrao_vercel(self):
        self.assertTrue(hasattr(binance_test, "handler"))
        self.assertTrue(hasattr(health, "handler"))
        self.assertTrue(hasattr(scan, "handler"))


if __name__ == "__main__":
    unittest.main()
