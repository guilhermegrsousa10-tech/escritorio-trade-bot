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

    def test_btc_precisa_78(self):
        # Calibração 2026-12-25: corte BTC/ETH do sinal manual 82 -> 78.
        self.assertEqual(signal.score_min_signal("BTCUSDT"), 78.0)
        self.assertEqual(signal.score_min_signal("ETHUSDT"), 78.0)
        self.assertEqual(signal.score_min_signal("SOLUSDT"), 75.0)
        _status, payload = _endpoint(
            [_opp("BTCUSDT", score=77.9, price=Decimal("100000"),
                  atr_value=Decimal("800"))],
            rules={"BTCUSDT": _rules("BTCUSDT", min_notional="50",
                                     tick="0.1", step="0.001")})
        self.assertIsNone(payload["signal"])
        self.assertIn("abaixo do corte de sinal (78)", payload["reason"])

    def test_sinal_completo_valido(self):
        _status, payload = _endpoint([_opp()])
        sig = payload["signal"]
        self.assertIsNotNone(sig, payload["reason"])
        self.assertEqual(sig["symbol"], "SOLUSDT")
        self.assertEqual(sig["market"], "futures")
        self.assertEqual(sig["side"], "LONG")
        self.assertTrue(sig["signal_id"].startswith("SOLUSDT-LONG-"))
        self.assertEqual(sig["entry"]["type"], "market")
        self.assertEqual(sig["entry"]["valid_minutes"], 10)
        stop = Decimal(sig["stop_loss"])
        target = Decimal(sig["take_profit"])
        price = Decimal(sig["current_price"])
        self.assertLess(stop, price)
        self.assertGreater(target, price)
        self.assertGreaterEqual(sig["reward_risk"], 3.5)
        self.assertLessEqual(sig["reward_risk"], 4.5)
        self.assertEqual(sig["rr"], 4)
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
            {"stretched_atr": 2.6},                       # esticado > 2,5 ATR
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




class RiskCapMinNotionalTests(unittest.TestCase):
    def test_contrato_5usdt_stop_09pct_cabe_em_005(self):
        # ATR 0,72 -> stop 1,25x = 0,90 (0,9% de 100). Notional mínimo
        # 5 USDT: risco = 5 x (0,9% stop + 0,1% taxas) = 0,05 exato.
        _status, payload = _endpoint(
            [_opp(score=85.0, atr_value=Decimal("0.72"),
                  atr_pct_1h=0.0072)],
            rules={"SOLUSDT": _rules("SOLUSDT", min_notional="5")})
        sig = payload["signal"]
        self.assertIsNotNone(sig, payload["reason"])
        self.assertLessEqual(sig["estimated_risk_usdt"], 0.05)
        self.assertEqual(sig["notional_usdt"], 5)

    def test_stop_maior_com_minimo_estoura_risco_signal_null(self):
        # ATR 1,0 -> stop 1,25%: 5 x (1,25%+0,1%) = 0,0675 > 0,05.
        _status, payload = _endpoint(
            [_opp(score=85.0, atr_value=Decimal("1"),
                  atr_pct_1h=0.01)],
            rules={"SOLUSDT": _rules("SOLUSDT", min_notional="5")})
        self.assertIsNone(payload["signal"])
        self.assertIn("dimensionamento", payload["reason"])
        self.assertIn("acima do teto", payload["reason"])


class BankrollTests(unittest.TestCase):
    def test_parse_bankroll_padrao_e_valores(self):
        self.assertEqual(signal.parse_bankroll(None), Decimal("5"))
        self.assertEqual(signal.parse_bankroll(""), Decimal("5"))
        self.assertEqual(signal.parse_bankroll("5.21"), Decimal("5.21"))
        self.assertEqual(signal.parse_bankroll("5,21"), Decimal("5.21"))
        self.assertEqual(signal.parse_bankroll("100000"), Decimal("100000"))

    def test_parse_bankroll_invalida(self):
        for raw in ("abc", "0", "0.99", "-5", "100001", "nan", "inf"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    signal.parse_bankroll(raw)

    def test_padrao_5_sem_parametro(self):
        _s, payload = _endpoint([_opp()])
        self.assertEqual(payload["bankroll_usdt"], 5.0)
        self.assertEqual(payload["risk_usdt"], 0.05)
        self.assertEqual(payload["signal"]["bankroll_usdt"], 5.0)
        self.assertEqual(payload["signal"]["risk_usdt"], 0.05)

    def test_banca_maior_permite_risco_maior(self):
        # Stop 1,25% (ATR 1,0): com banca 5 o mínimo 5 USDT estoura
        # 0,05 (null); com banca 20, risco 1% = 0,20 e o sinal sai
        # com risco estimado acima de 0,05, sem passar de 0,20.
        opp = _opp(score=85.0, atr_value=Decimal("1"), atr_pct_1h=0.01)
        _s, small = signal.run_signal_endpoint(
            scan_fn=lambda: ([opp], ["nota"], {"SOLUSDT": _rules()}),
            clock=lambda: 1000.0, wall_clock=lambda: NOW, cache={},
            bankroll=Decimal("5"))
        self.assertIsNone(small["signal"])
        _s, big = signal.run_signal_endpoint(
            scan_fn=lambda: ([opp], ["nota"], {"SOLUSDT": _rules()}),
            clock=lambda: 1000.0, wall_clock=lambda: NOW, cache={},
            bankroll=Decimal("20"))
        sig = big["signal"]
        self.assertIsNotNone(sig, big["reason"])
        self.assertEqual(big["bankroll_usdt"], 20.0)
        self.assertEqual(big["risk_usdt"], 0.20)
        self.assertEqual(sig["risk_cap_usdt"], 0.20)
        self.assertGreater(sig["estimated_risk_usdt"], 0.05)
        self.assertLessEqual(sig["estimated_risk_usdt"], 0.20)

    def test_cache_separa_por_banca(self):
        calls = []
        cache = {}

        def fake_scan():
            calls.append(1)
            return [_opp()], ["nota"], {"SOLUSDT": _rules()}

        for bankroll in (Decimal("5"), Decimal("5.21"), Decimal("5.21")):
            signal.run_signal_endpoint(
                scan_fn=fake_scan, clock=lambda: 1000.0,
                wall_clock=lambda: NOW, cache=cache, bankroll=bankroll)
        # 5 e 5,21 são chaves distintas; repetição de 5,21 é cache.
        self.assertEqual(len(calls), 2)
