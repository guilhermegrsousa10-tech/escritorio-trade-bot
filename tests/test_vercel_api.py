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


class VercelConfigTests(unittest.TestCase):
    def test_vercel_json_sin1_e_duracao_conservadora(self):
        config = json.loads((ROOT / "vercel.json").read_text())
        self.assertEqual(config["regions"], ["sin1"])  # nunca iad1/US
        self.assertIsNone(config["framework"])  # preset Other: api/ vira função
        self.assertEqual(config["functions"]["api/*.py"]["maxDuration"], 15)

    def test_handlers_existem_no_padrao_vercel(self):
        self.assertTrue(hasattr(binance_test, "handler"))
        self.assertTrue(hasattr(health, "handler"))


if __name__ == "__main__":
    unittest.main()
