"""Testes de api/check.py e api/run.py com a Binance mockada.

Nenhum teste chama a Binance de verdade nem usa secret real:
o cliente é sempre um fake injetado.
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


check = _load("vercel_check", "api/check.py")
run = _load("vercel_run", "api/run.py")
bot = run.bot

TOKEN = "segredo-de-teste"
KEY = "api-key-de-teste"
PEM = "-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----"


def rules(symbol="SOLUSDT", min_notional="5", step="0.01", tick="0.01"):
    return bot.SymbolRules(
        symbol=symbol, status="TRADING", contract_type="PERPETUAL",
        quote_asset="USDT", margin_asset="USDT",
        tick_size=Decimal(tick), step_size=Decimal(step),
        min_qty=Decimal(step), max_qty=Decimal("100000"),
        min_notional=Decimal(min_notional))


def opportunity(symbol="SOLUSDT", score=80.0, price="100", atr="1"):
    return bot.Opportunity(
        symbol=symbol, side="LONG", score=score,
        price=Decimal(price), atr_value=Decimal(atr),
        reasons=["1h tendência +0.80"], rejections=[])


class FakeClient:
    """Cliente Binance falso: registra chamadas, nunca sai da máquina."""

    def __init__(self, positions=None, open_orders=None, open_algo=None,
                 hedge=False, income_today="0", protection_fails=False,
                 fail_signed_get=None):
        self.has_credentials = True
        self.positions = positions or []
        self.open_orders = open_orders or []
        self.open_algo = open_algo or []
        self.hedge = hedge
        self.income_today = income_today
        self.protection_fails = protection_fails
        self.fail_signed_get = fail_signed_get
        self.get_calls = []
        self.writes = []

    def sync_time(self):
        self.get_calls.append(("sync_time", None))

    def signed_get(self, path, params=None):
        self.get_calls.append((path, params))
        if self.fail_signed_get is not None:
            raise self.fail_signed_get
        if path == "/fapi/v3/balance":
            return [{"asset": "USDT", "balance": "5.0",
                     "availableBalance": "5.0"}]
        if path == "/fapi/v3/positionRisk":
            return self.positions
        if path == "/fapi/v1/openOrders":
            return self.open_orders
        if path == "/fapi/v1/openAlgoOrders":
            return self.open_algo
        if path == "/fapi/v1/positionSide/dual":
            return {"dualSidePosition": self.hedge}
        if path == "/fapi/v1/income":
            if params and params.get("incomeType") == "REALIZED_PNL":
                return [{"asset": "USDT", "income": self.income_today}]
            return []
        raise AssertionError(path)

    def signed_write(self, method, path, params):
        self.writes.append((method, path, dict(params)))
        if path == "/fapi/v1/order":
            if params.get("reduceOnly") == "true":  # fechamento emergencial
                self.positions = []
            return {"executedQty": params["quantity"], "avgPrice": "100",
                    "clientOrderId": params["newClientOrderId"]}
        if path == "/fapi/v1/algoOrder" and method == "POST":
            if self.protection_fails:
                raise bot.BinanceError("mock", code=-1013, status=400)
            return {"algoId": 1, "clientAlgoId": params["clientAlgoId"]}
        return {}


def scan_with(opp):
    return lambda client: ([opp], ["nota"], {opp.symbol: rules(opp.symbol)})


class CheckEndpointTests(unittest.TestCase):
    def test_sem_secrets_503_e_nao_chama_binance(self):
        calls = []
        status, payload = check.run_check_endpoint(
            TOKEN, TOKEN, "", "",
            client_factory=lambda k, p: calls.append(1))
        self.assertEqual(status, 503)
        self.assertEqual(payload["outcome"], "binance_secrets_not_configured")
        self.assertEqual(calls, [])

    def test_token_errado_401_e_nao_chama_binance(self):
        calls = []
        status, payload = check.run_check_endpoint(
            "errado", TOKEN, KEY, PEM,
            client_factory=lambda k, p: calls.append(1))
        self.assertEqual(status, 401)
        self.assertEqual(calls, [])

    def test_check_ok_somente_leitura_com_saldo_e_modo(self):
        fake = FakeClient(positions=[{
            "symbol": "SOLUSDT", "positionAmt": "0.05",
            "entryPrice": "100", "markPrice": "101",
            "unRealizedProfit": "0.05", "leverage": "2",
            "marginType": "isolated", "liquidationPrice": "60"}])
        status, payload = check.run_check_endpoint(
            TOKEN, TOKEN, KEY, PEM, client_factory=lambda k, p: fake)
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["balance_usdt"], 5.0)
        self.assertEqual(payload["available_usdt"], 5.0)
        self.assertEqual(payload["position_mode"], "one_way")
        self.assertEqual(payload["positions"][0]["side"], "LONG")
        self.assertFalse(payload["daily_loss_lock"])
        self.assertEqual(fake.writes, [])  # nenhuma ordem
        dumped = json.dumps(payload)
        for forbidden in (KEY, "PRIVATE KEY", "signature", "X-MBX"):
            self.assertNotIn(forbidden, dumped)

    def test_check_418_sem_retry_e_sem_corpo_cru(self):
        fake = FakeClient(fail_signed_get=bot.BinanceError(
            "IP banned until 9999999999999 segredo", code=-1003, status=418,
            retry_after_seconds=900,
            banned_until="2026-12-27T03:38:00+00:00"))
        status, payload = check.run_check_endpoint(
            TOKEN, TOKEN, KEY, PEM, client_factory=lambda k, p: fake)
        self.assertEqual(status, 200)
        self.assertEqual(payload["outcome"], "binance_http_418")
        self.assertEqual(payload["retry_after_seconds"], 900)
        self.assertNotIn("segredo", json.dumps(payload))
        # sync_time (fake) + 1 leitura que falhou: sem retry.
        self.assertEqual(len(fake.get_calls), 2)


class RunEndpointTests(unittest.TestCase):
    def _run(self, fake, trading="true", scan_fn=None, key=KEY, pem=PEM):
        return run.run_trade_endpoint(
            TOKEN, TOKEN, trading, key, pem,
            client_factory=lambda k, p: fake,
            scan_fn=scan_fn or scan_with(opportunity()))

    def test_desligado_nao_chama_binance_nem_ordena(self):
        calls = []
        status, payload = run.run_trade_endpoint(
            TOKEN, TOKEN, "false", KEY, PEM,
            client_factory=lambda k, p: calls.append(1))
        self.assertEqual(status, 200)
        self.assertEqual(payload["outcome"], "trading_disabled")
        self.assertFalse(payload["trading_enabled"])
        self.assertEqual(calls, [])

    def test_ligado_sem_secrets_503_sem_ordens(self):
        calls = []
        status, payload = run.run_trade_endpoint(
            TOKEN, TOKEN, "true", "", "",
            client_factory=lambda k, p: calls.append(1))
        self.assertEqual(status, 503)
        self.assertEqual(payload["outcome"], "binance_secrets_not_configured")
        self.assertFalse(payload["trading_enabled"])
        self.assertEqual(calls, [])

    def test_abre_uma_posicao_com_stop_e_alvo(self):
        fake = FakeClient()
        status, payload = self._run(fake)
        self.assertEqual(status, 200)
        self.assertEqual(payload["outcome"], "opened_protected")
        self.assertTrue(payload["trading_enabled"])
        attempt = payload["attempts"][0]
        self.assertLessEqual(attempt["estimated_risk_usdt"], 0.10)
        self.assertLessEqual(attempt["margin_usdt"], 2.50)
        paths = [(m, p) for m, p, _ in fake.writes]
        self.assertEqual(paths, [
            ("POST", "/fapi/v1/marginType"),
            ("POST", "/fapi/v1/leverage"),
            ("POST", "/fapi/v1/order"),
            ("POST", "/fapi/v1/algoOrder"),
            ("POST", "/fapi/v1/algoOrder"),
        ])
        entry = fake.writes[2][2]
        self.assertTrue(entry["newClientOrderId"].startswith("etb-entry-"))
        stop, target = fake.writes[3][2], fake.writes[4][2]
        self.assertEqual(stop["type"], "STOP_MARKET")
        self.assertEqual(target["type"], "TAKE_PROFIT_MARKET")
        for protection in (stop, target):
            self.assertEqual(protection["reduceOnly"], "true")
            self.assertEqual(protection["quantity"], entry["quantity"])
        self.assertLess(Decimal(stop["triggerPrice"]), Decimal("100"))
        self.assertGreater(Decimal(target["triggerPrice"]), Decimal("100"))
        dumped = json.dumps(payload)
        for forbidden in (KEY, "PRIVATE KEY", "signature", "balance_usdt"):
            self.assertNotIn(forbidden, dumped)

    def test_trava_diaria_bloqueia(self):
        fake = FakeClient(income_today="-0.60")
        status, payload = self._run(fake)
        self.assertEqual(payload["outcome"], "daily_loss_lock")
        self.assertTrue(payload["daily_loss_lock"])
        self.assertEqual(fake.writes, [])

    def test_posicao_existente_bloqueia(self):
        fake = FakeClient(positions=[{
            "symbol": "BTCUSDT", "positionAmt": "0.001",
            "entryPrice": "100000", "markPrice": "100000",
            "unRealizedProfit": "0", "leverage": "20",
            "marginType": "isolated", "liquidationPrice": "95000"}])
        status, payload = self._run(fake)
        self.assertEqual(payload["outcome"], "already_open")
        self.assertEqual(fake.writes, [])

    def test_ordem_aberta_bloqueia_e_hedge_recusa(self):
        fake = FakeClient(open_algo=[{"symbol": "SOLUSDT"}])
        _, payload = self._run(fake)
        self.assertEqual(payload["outcome"], "already_open")
        self.assertEqual(fake.writes, [])
        fake = FakeClient(hedge=True)
        _, payload = self._run(fake)
        self.assertEqual(payload["outcome"], "hedge_mode_refused")
        self.assertEqual(fake.writes, [])

    def test_score_abaixo_do_minimo_nao_opera(self):
        fake = FakeClient()
        _, payload = self._run(fake, scan_fn=scan_with(opportunity(score=71.0)))
        self.assertEqual(payload["outcome"], "no_opportunity")
        self.assertEqual(fake.writes, [])
        # BTC precisa de 82: 81 não entra.
        fake = FakeClient()
        btc = opportunity("BTCUSDT", score=81.0, price="100000", atr="800")
        _, payload = self._run(fake, scan_fn=scan_with(btc))
        self.assertEqual(payload["outcome"], "no_opportunity")
        self.assertEqual(fake.writes, [])

    def test_protecao_falha_fecha_emergencial(self):
        fake = FakeClient(
            positions=[{"symbol": "SOLUSDT", "positionAmt": "0.05",
                        "entryPrice": "100", "markPrice": "100",
                        "unRealizedProfit": "0", "leverage": "1",
                        "marginType": "isolated", "liquidationPrice": "50"}],
            protection_fails=True)
        # Posição pré-existente bloquearia no endpoint; testa a execução
        # direta, que é onde a proteção falha depois da entrada.
        result = bot.execute_opportunity(
            fake, opportunity(), rules(), Decimal("5"))
        self.assertEqual(result["outcome"], "protection_failed_closed")
        emergency = [w for w in fake.writes
                     if w[1] == "/fapi/v1/order"
                     and w[2].get("reduceOnly") == "true"]
        self.assertEqual(len(emergency), 1)
        self.assertEqual(fake.positions, [])

    def test_418_sem_retry(self):
        fake = FakeClient(fail_signed_get=bot.BinanceError(
            "ban", code=-1003, status=418, retry_after_seconds=900,
            banned_until="2026-12-27T03:38:00+00:00"))
        status, payload = self._run(fake)
        self.assertEqual(status, 200)
        self.assertEqual(payload["outcome"], "binance_http_418")
        self.assertEqual(payload["retry_after_seconds"], 900)
        self.assertEqual(fake.writes, [])
        self.assertEqual(len(fake.get_calls), 2)  # sync + 1 leitura

    def test_client_order_id_deterministico_na_janela(self):
        from datetime import datetime, timezone
        t1 = datetime(2026, 12, 25, 21, 32, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 25, 21, 34, 59, tzinfo=timezone.utc)
        t3 = datetime(2026, 12, 25, 21, 35, tzinfo=timezone.utc)
        self.assertEqual(bot.client_order_id("entry", "SOLUSDT", t1),
                         bot.client_order_id("entry", "SOLUSDT", t2))
        self.assertNotEqual(bot.client_order_id("entry", "SOLUSDT", t1),
                            bot.client_order_id("entry", "SOLUSDT", t3))


class HandlerTests(unittest.TestCase):
    def test_handlers_existem_no_padrao_vercel(self):
        self.assertTrue(hasattr(check, "handler"))
        self.assertTrue(hasattr(run, "handler"))


if __name__ == "__main__":
    unittest.main()
