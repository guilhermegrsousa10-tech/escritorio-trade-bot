import base64
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot  # noqa: E402


def rules(symbol="SOLUSDT", min_notional="5", step="0.01", tick="0.01", min_qty="0.01"):
    return bot.SymbolRules(
        symbol=symbol, status="TRADING", contract_type="PERPETUAL",
        quote_asset="USDT", margin_asset="USDT",
        tick_size=Decimal(tick), step_size=Decimal(step),
        min_qty=Decimal(min_qty), max_qty=Decimal("100000"),
        min_notional=Decimal(min_notional),
    )


class SignatureTests(unittest.TestCase):
    def test_ed25519_signature_verifies(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        payload = "symbol=BTCUSDT&timestamp=123"
        signature = base64.b64decode(bot.sign_payload(pem, payload))
        key.public_key().verify(signature, payload.encode())  # não levanta


class FilterTests(unittest.TestCase):
    def test_floor_and_ceil_to_step(self):
        self.assertEqual(bot.floor_to_step(Decimal("1.239"), Decimal("0.01")), Decimal("1.23"))
        self.assertEqual(bot.ceil_to_step(Decimal("1.231"), Decimal("0.01")), Decimal("1.24"))

    def test_tick_rounding_direction(self):
        self.assertEqual(bot.round_to_tick(Decimal("99.999"), Decimal("0.01"), "down"), Decimal("99.99"))
        self.assertEqual(bot.round_to_tick(Decimal("100.001"), Decimal("0.01"), "up"), Decimal("100.01"))


class SizingTests(unittest.TestCase):
    def test_common_order_respects_risk_and_margin(self):
        sized, reasons = bot.size_order(
            rules(), "LONG", Decimal("100"), Decimal("1"), Decimal("5"))
        self.assertIsNotNone(sized, reasons)
        self.assertLessEqual(sized.estimated_risk, Decimal("0.10"))
        self.assertLessEqual(sized.notional, Decimal("10"))
        self.assertLessEqual(sized.leverage, 5)
        self.assertLess(sized.margin, Decimal("5"))
        self.assertLess(sized.stop_price, Decimal("100"))
        self.assertGreater(sized.take_profit_price, Decimal("100"))

    def test_btc_min_notional_with_higher_leverage_cap(self):
        sized, reasons = bot.size_order(
            rules("BTCUSDT", min_notional="50", step="0.0001", tick="0.1", min_qty="0.0001"),
            "LONG", Decimal("100000"), Decimal("300"), Decimal("5"))
        self.assertIsNotNone(sized, reasons)
        self.assertGreaterEqual(sized.notional, Decimal("50"))
        self.assertLessEqual(sized.estimated_risk, Decimal("0.25"))
        self.assertLessEqual(sized.leverage, 20)
        self.assertLessEqual(sized.margin, Decimal("2.50"))

    def test_rejects_when_minimum_risk_too_big(self):
        sized, reasons = bot.size_order(
            rules("BTCUSDT", min_notional="50", step="0.001", tick="0.1", min_qty="0.001"),
            "LONG", Decimal("100000"), Decimal("3000"), Decimal("5"))
        self.assertIsNone(sized)
        self.assertTrue(reasons)

    def test_daily_loss_lock(self):
        self.assertFalse(bot.daily_loss_exceeded(Decimal("-0.49")))
        self.assertTrue(bot.daily_loss_exceeded(Decimal("-0.50")))
        self.assertTrue(bot.daily_loss_exceeded(Decimal("-0.75")))


class ScoreTests(unittest.TestCase):
    def _view(self, trend=0.8, momentum=0.6, structure=0.7):
        return bot.TimeframeView(
            label="1h", trend=trend, momentum=momentum, rsi_value=62,
            atr_pct=0.01, volume_ratio=1.6, structure=structure, stretched=0.8,
            support_dist_pct=0.02, resistance_dist_pct=0.03, last_close=100.0)

    def test_strong_long_scores_above_weak(self):
        views = {"15m": self._view(), "1h": self._view(), "4h": self._view()}
        strong = bot.score_symbol("SOLUSDT", views, 0.6, 0.03, -0.0002,
                                  3.0, 0.8, 1.3, 80_000_000, 0.0001)
        weak_views = {k: self._view(0.05, 0.0, 0.0) for k in views}
        weak = bot.score_symbol("SOLUSDT", weak_views, 0.0, 0.0, 0.0015,
                                -4.0, 2.5, 0.6, 2_000_000, 0.0012)
        self.assertEqual(strong.side, "LONG")
        self.assertGreater(strong.score, weak.score)
        self.assertGreaterEqual(strong.score, bot.COMMON_SCORE_MIN)

    def test_indicators_on_uptrend(self):
        candles = []
        price = 100.0
        for i in range(120):
            price *= 1.002
            candles.append(bot.Candle(i, price, price * 1.003, price * 0.999,
                                      price, 1000, 100000, 60000))
        view = bot.analyze_timeframe("1h", candles)
        self.assertIsNotNone(view)
        self.assertGreater(view.trend, 0.3)
        self.assertGreater(view.rsi_value, 55)


if __name__ == "__main__":
    unittest.main()


class RateLimitBackoffTests(unittest.TestCase):
    NOW = 1_767_000_000.0  # instante fixo p/ testes determinísticos

    def test_parse_retry_after_seconds_and_http_date(self):
        self.assertEqual(bot.parse_retry_after("120", self.NOW), 120)
        self.assertIsNone(bot.parse_retry_after(None, self.NOW))
        self.assertIsNone(bot.parse_retry_after("lixo", self.NOW))
        from email.utils import formatdate
        header = formatdate(self.NOW + 300, usegmt=True)
        self.assertEqual(bot.parse_retry_after(header, self.NOW), 300)

    def test_parse_banned_until_ms_and_seconds(self):
        msg = "Way too many requests; IP banned until %d. Please use websocket" % int((self.NOW + 900) * 1000)
        self.assertAlmostEqual(bot.parse_banned_until(msg, self.NOW), self.NOW + 900, places=3)
        msg_s = "IP banned until %d" % int(self.NOW + 600)
        self.assertEqual(bot.parse_banned_until(msg_s, self.NOW), self.NOW + 600)
        self.assertIsNone(bot.parse_banned_until("sem ban aqui", self.NOW))
        # Timestamp absurdo (longe demais) é ignorado.
        self.assertIsNone(bot.parse_banned_until("IP banned until 9999999999999", self.NOW))

    def test_backoff_prefers_longest_signal_and_defaults(self):
        retry, until = bot.rate_limit_backoff(
            418, {"Retry-After": "60"},
            "IP banned until %d" % int((self.NOW + 1800) * 1000), self.NOW)
        self.assertEqual(retry, 1800)
        self.assertTrue(until.endswith("+00:00"))
        retry, _ = bot.rate_limit_backoff(418, {}, "sem detalhe", self.NOW)
        self.assertEqual(retry, 15 * 60)
        retry, _ = bot.rate_limit_backoff(429, None, "", self.NOW)
        self.assertEqual(retry, 60)

    def test_http_418_error_is_sanitized_with_backoff(self):
        import io
        import json as json_mod
        import urllib.error
        from unittest import mock

        body = json_mod.dumps({
            "code": -1003,
            "msg": "Way too many requests; IP banned until %d." % int((bot.time.time() + 1200) * 1000),
        }).encode()
        http_error = urllib.error.HTTPError(
            "https://fapi.binance.com/fapi/v1/time", 418, "I'm a teapot",
            {"Retry-After": "30"}, io.BytesIO(body))
        client = bot.BinanceClient()
        with mock.patch("urllib.request.urlopen", side_effect=http_error):
            with self.assertRaises(bot.BinanceError) as ctx:
                client.public_get("/fapi/v1/time")
        exc = ctx.exception
        self.assertEqual(exc.status, 418)
        self.assertGreaterEqual(exc.retry_after_seconds, 1100)
        self.assertIsNotNone(exc.banned_until)
        # Corpo cru da Binance não vaza na mensagem.
        self.assertNotIn("Way too many", str(exc))
