#!/usr/bin/env python3
"""Watchlist das famosas sempre na análise profunda do scan.

Mockado: nenhum acesso à Binance. Prova que SOL/XRP/BNB/DOGE/ADA/
LINK/AVAX/DOT/LTC/NEAR entram na profunda mesmo fora dos melhores
da triagem, sem duplicar, e que o corte de sinal não muda.
"""
import importlib.util
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bot  # noqa: E402


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


signal_api = _load("vercel_signal_watchlist", "api/signal.py")


def _rules(symbol):
    return SimpleNamespace(
        symbol=symbol, status="TRADING", contract_type="PERPETUAL",
        quote_asset="USDT", margin_asset="USDT")


def _snapshot(symbols, hot):
    """hot = símbolos com volume alto (dominam a triagem)."""
    return {
        "rules": {s: _rules(s) for s in symbols},
        "tickers": {
            s: {"symbol": s,
                "quoteVolume": "900000000" if s in hot else "1000",
                "priceChangePercent": "5"}
            for s in symbols},
        "premiums": {s: {"symbol": s, "lastFundingRate": "0.0001"}
                     for s in symbols},
        "books": {s: {"symbol": s, "bidPrice": "100", "askPrice": "100.01"}
                  for s in symbols},
    }


def _fake_views(client, symbol, **kwargs):
    view = SimpleNamespace(trend=0.5)
    return {"15m": view, "1h": view, "4h": view}


def _fake_score(**kwargs):
    symbol = kwargs["symbol"]
    return SimpleNamespace(
        symbol=symbol, side="LONG", score=60.0, price=Decimal("100"),
        reasons=[], rejections=[], funding_rate=0.0001,
        atr_value=Decimal("1"), market="futures",
        stretched_atr=0.0, rsi_1h=55.0, atr_pct_1h=0.01,
        timeframe_conflict=False)


class WatchlistScanTest(unittest.TestCase):
    def _run_scan(self, symbols, hot, deep_limit=12):
        evaluated = []

        def score_spy(**kwargs):
            evaluated.append(kwargs["symbol"])
            return _fake_score(**kwargs)

        with patch.object(bot, "fetch_market_snapshot",
                          return_value=_snapshot(symbols, hot)), \
             patch.object(bot, "fetch_views", side_effect=_fake_views), \
             patch.object(bot, "derivatives_context",
                          return_value=(None, None, None)), \
             patch.object(bot, "score_symbol", side_effect=score_spy):
            opps, notes, _rules_by, counts = bot.scan_futures_with_counts(
                object(), deep_limit=deep_limit, derivatives_limit=6,
                max_workers=1)
        return opps, notes, counts, evaluated

    def test_watchlist_sempre_na_profunda_mesmo_fora_da_triagem(self):
        hot = [f"HOT{i}USDT" for i in range(15)]
        symbols = ["BTCUSDT", "ETHUSDT", *bot.WATCHLIST, *hot]
        _opps, notes, counts, evaluated = self._run_scan(
            symbols, hot=set(hot))
        for symbol in bot.WATCHLIST:
            self.assertIn(symbol, evaluated)
        self.assertIn("BTCUSDT", evaluated)
        self.assertIn("ETHUSDT", evaluated)
        self.assertEqual(counts["watchlist_included"], list(bot.WATCHLIST))
        self.assertEqual(counts["deep_analyzed"], len(evaluated))
        self.assertTrue(any("Watchlist" in n for n in notes))

    def test_sem_duplicar_quando_watchlist_ja_esta_no_topo(self):
        hot = ["SOLUSDT", "XRPUSDT"] + [f"HOT{i}USDT" for i in range(10)]
        symbols = ["BTCUSDT", "ETHUSDT", *bot.WATCHLIST, *hot]
        _opps, _notes, counts, evaluated = self._run_scan(
            symbols, hot=set(hot))
        self.assertEqual(len(evaluated), len(set(evaluated)))
        self.assertEqual(evaluated.count("SOLUSDT"), 1)
        self.assertEqual(counts["watchlist_included"], list(bot.WATCHLIST))

    def test_watchlist_ausente_do_mercado_nao_quebra(self):
        symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "AAAUSDT"]
        _opps, _notes, counts, evaluated = self._run_scan(
            symbols, hot={"AAAUSDT"})
        self.assertEqual(counts["watchlist_included"], ["SOLUSDT"])
        self.assertIn("SOLUSDT", evaluated)


class WatchlistSignalCutTest(unittest.TestCase):
    def test_corte_nao_muda_para_watchlist(self):
        # SOL com score 74 (< 75): analisada, mas NÃO vira sinal.
        opp = _fake_score(symbol="SOLUSDT")
        opp.score = 74.0
        payload = signal_api.build_signal_payload(
            [opp], [], {}, now_epoch=1_800_000_000, duration=1.0,
            counts={"watchlist_included": list(bot.WATCHLIST)},
            bankroll=Decimal("5.21"))
        self.assertIsNone(payload["signal"])
        self.assertEqual(payload["watchlist_included"], list(bot.WATCHLIST))
        self.assertEqual(signal_api.score_min_signal("SOLUSDT"), 75.0)
        self.assertEqual(signal_api.score_min_signal("BTCUSDT"), 78.0)


if __name__ == "__main__":
    unittest.main()
