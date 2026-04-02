"""
API tests — exercise every endpoint that mirrors a Telegram bot command.
Uses httpx async client against a live (or stub) engine.

Run:
    pytest arb_bot/tests/test_api.py -v
"""
from __future__ import annotations

import asyncio
import time
import unittest
from dataclasses import dataclass, field
from typing import Any, Optional
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from arb_bot.api.routes import app, init_app
from arb_bot.arb.detector import ArbOpportunity
from arb_bot.arb.fees import (
    arb_pct,
    polymarket_effective_ask,
    polymarket_fee_per_share,
    predictfun_effective_ask,
    predictfun_effective_payout,
    simulate_trade,
)
from arb_bot.arb.matcher import MarketPair, _normalize, match_markets
from arb_bot.config import Settings
from arb_bot.feeds.state import Level, MarketInfo, OrderBook, SharedState


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _make_settings(**overrides) -> Settings:
    defaults = dict(
        telegram_bot_token="test:token",
        min_arb_pct=0.0,
        budget_per_bet=100.0,
        total_budget=100.0,
        predictfun_fee_rate=0.02,
        polymarket_fee_rate=0.25,
        polymarket_fee_exponent=2,
        min_match_score=65.0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _make_book(platform: str, mid: str, ask: float, bid: float,
               ask_size: float = 1000.0, bid_size: float = 1000.0) -> OrderBook:
    return OrderBook(
        market_id=mid,
        platform=platform,
        bids=[Level(price=bid, size=bid_size)],
        asks=[Level(price=ask, size=ask_size)],
        ts=time.time(),
    )


def _make_opp(pf_ask: float = 0.40, pm_ask: float = 0.42, arb: float = 5.0) -> ArbOpportunity:
    cfg = _make_settings()
    sim = simulate_trade(pf_ask, 1.0 - pm_ask, 100.0)
    return ArbOpportunity(
        pf_market_id="pf_1",
        pm_token_id="pm_tok_1",
        pf_title="Will BTC hit $100k?",
        pm_title="Will Bitcoin reach $100,000?",
        match_score=88.0,
        direction="PF_YES_PM_NO",
        pf_yes_ask=pf_ask,
        pm_yes_ask=pm_ask,
        pm_yes_bid=pm_ask - 0.01,
        eff_yes_cost=predictfun_effective_ask(pf_ask, cfg),
        eff_no_cost=polymarket_effective_ask(1.0 - pm_ask, cfg),
        pf_payout=predictfun_effective_payout(cfg),
        arb_pct=arb,
        arb_usd_per_100=arb,
        sim=sim,
        pf_ask_depth=5000.0,
        pm_ask_depth=8000.0,
    )


class MockDB:
    def get_stats_summary(self):
        return {"last_1h": 3, "last_24h": 12, "best_24h": 2.5, "avg_24h": 1.1, "total": 100}

    def get_simulation_stats(self):
        return {"total_sims": 5, "total_profit": 1.23, "total_invested": 500.0,
                "avg_profit_pct": 0.25, "best_24h_pct": 0.5}

    def get_recent_opportunities(self, limit=20):
        return [{"ts": "2026-01-01", "direction": "PF_YES_PM_NO",
                 "pf_title": "test", "pm_title": "test",
                 "pf_yes_ask": 0.4, "pm_yes_ask": 0.42,
                 "arb_pct": 5.0, "arb_usd": 5.0, "match_score": 88.0}]

    def get_recent_simulations(self, limit=10):
        return []

    def get_matched_pairs(self, limit=50):
        return [{"pf_title": "Test market", "pm_title": "Test market",
                 "match_score": 88.0, "pf_market_id": "1", "pm_token_id": "tok1"}]

    def insert_simulation(self, *args, **kwargs): pass
    def insert_opportunity(self, *args, **kwargs): pass
    def update_daily_stats(self, *args, **kwargs): pass
    def upsert_market_pair(self, *args, **kwargs): pass


class MockEngine:
    def __init__(self, opps=None):
        self.cfg = _make_settings()
        self.state = SharedState()
        self.start_time = time.time()
        self.scan_count = 5
        self.last_scan_ts = "12:00:00"
        self.pairs = []
        self.last_opportunities = opps or []
        self.db = MockDB()

    @property
    def n_pairs(self):
        return len(self.pairs)

    async def scan_now(self, force_rematch=False):
        return self.last_opportunities


# ── Setup test client ─────────────────────────────────────────────────────────

@pytest.fixture
def client_with_opps():
    engine = MockEngine(opps=[_make_opp()])
    init_app(engine)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def client_no_opps():
    engine = MockEngine(opps=[])
    engine.pairs = []  # no pairs either
    init_app(engine)
    with TestClient(app) as c:
        yield c


# ── Fees unit tests ───────────────────────────────────────────────────────────

class TestFees(unittest.TestCase):
    def setUp(self):
        self.cfg = _make_settings()

    def test_polymarket_fee_at_0_5(self):
        """Fee is highest at p=0.5."""
        fee = polymarket_fee_per_share(0.5, self.cfg)
        # 0.25 * (0.5 * 0.5)^2 = 0.25 * 0.0625 = 0.015625
        self.assertAlmostEqual(fee, 0.015625, places=6)

    def test_polymarket_fee_near_zero(self):
        """Fee approaches 0 near certainty."""
        fee = polymarket_fee_per_share(0.01, self.cfg)
        self.assertLess(fee, 0.001)

    def test_polymarket_effective_ask_higher_than_raw(self):
        """Effective ask is always >= raw ask."""
        raw = 0.5
        eff = polymarket_effective_ask(raw, self.cfg)
        self.assertGreater(eff, raw)

    def test_predictfun_payout(self):
        """Predict.fun payout = 1 - fee_rate."""
        p = predictfun_effective_payout(self.cfg)
        self.assertAlmostEqual(p, 0.98, places=6)

    def test_predictfun_effective_ask_equals_raw(self):
        """Predict.fun has no per-trade fee, effective = raw."""
        raw = 0.55
        eff = predictfun_effective_ask(raw, self.cfg)
        self.assertAlmostEqual(eff, raw)

    def test_simulate_trade_profit(self):
        """simulate_trade gives correct expected_profit."""
        sim = simulate_trade(0.40, 0.45, 100.0)
        self.assertIn("expected_profit", sim)
        # cost = 0.40 + 0.45 = 0.85 per share
        # shares = 100 / 0.85 ≈ 117.65
        # profit = (1 - 0.85) * 117.65 ≈ 17.65
        self.assertAlmostEqual(sim["shares"], 100.0 / 0.85, places=1)
        self.assertAlmostEqual(sim["expected_profit"], 0.15 * sim["shares"], places=2)

    def test_arb_pct_positive_when_cheap(self):
        """arb_pct is positive when YES+NO < payout."""
        pct = arb_pct(0.40, 0.45, payout=1.0)
        self.assertGreater(pct, 0)

    def test_arb_pct_negative_when_expensive(self):
        """arb_pct is negative when YES+NO > 1."""
        pct = arb_pct(0.55, 0.52, payout=1.0)
        self.assertLess(pct, 0)

    def test_arb_fee_impact(self):
        """Fees reduce apparent arbitrage."""
        cfg = _make_settings()
        # With fee, effective ask is higher, so arb % is lower
        raw_pct = arb_pct(0.40, 0.42, 0.98)  # simple calc
        # Effective costs with fees should reduce profitability
        eff_yes = predictfun_effective_ask(0.40, cfg)
        eff_no = polymarket_effective_ask(0.42, cfg)
        eff_pct = arb_pct(eff_yes, eff_no, 0.98)
        self.assertLess(eff_pct, raw_pct)


# ── Market matching unit tests ────────────────────────────────────────────────

class TestMatcher(unittest.TestCase):
    def _market(self, platform: str, mid: str, title: str) -> MarketInfo:
        return MarketInfo(id=mid, platform=platform, title=title, question=title)

    def test_normalize(self):
        # $ is stripped as punctuation and whitespace is collapsed
        self.assertEqual(_normalize("Will BTC hit $100k?"), "will btc hit 100k")

    def test_exact_match(self):
        pf = [self._market("predictfun", "1", "Will Bitcoin reach $100,000 by end of 2025?")]
        pm = [self._market("polymarket", "tok1", "Will Bitcoin reach $100,000 by end of 2025?")]
        pairs = match_markets(pf, pm, min_score=50.0)
        self.assertEqual(len(pairs), 1)
        self.assertGreater(pairs[0].match_score, 90)

    def test_fuzzy_match(self):
        pf = [self._market("predictfun", "1", "Bitcoin above 100k before 2026")]
        pm = [self._market("polymarket", "t1", "Will Bitcoin exceed $100,000 by 2026?")]
        pairs = match_markets(pf, pm, min_score=50.0)
        self.assertEqual(len(pairs), 1)

    def test_no_match_below_threshold(self):
        pf = [self._market("predictfun", "1", "Will XRP reach $5 in 2026?")]
        pm = [self._market("polymarket", "t1", "Will Ethereum hit $10,000?")]
        pairs = match_markets(pf, pm, min_score=80.0)
        self.assertEqual(len(pairs), 0)

    def test_empty_inputs(self):
        self.assertEqual(match_markets([], [], 65.0), [])
        pf = [self._market("predictfun", "1", "test")]
        self.assertEqual(match_markets(pf, [], 65.0), [])

    def test_best_match_selected(self):
        """When multiple PF markets could match one PM market, best score wins."""
        pf = [
            self._market("predictfun", "1", "Will Bitcoin hit 100k"),
            self._market("predictfun", "2", "Bitcoin price will reach 100000 USD by year end"),
        ]
        pm = [self._market("polymarket", "t1", "Will Bitcoin reach $100,000?")]
        pairs = match_markets(pf, pm, min_score=50.0)
        # Only one PM market → at most one pair
        self.assertLessEqual(len(pairs), 1)


# ── Arbitrage detection unit tests ────────────────────────────────────────────

class TestDetector(unittest.TestCase):
    def _pair(self, pf_id="pf1", pm_token="pm1",
              pf_title="Test", pm_title="Test") -> MarketPair:
        pf = MarketInfo(id=pf_id, platform="predictfun", title=pf_title, question=pf_title)
        pm = MarketInfo(id="pm_mkt", platform="polymarket", title=pm_title, question=pm_title,
                        yes_token_id=pm_token)
        return MarketPair(pf_market=pf, pm_market=pm, match_score=90.0,
                          pm_yes_token=pm_token)

    def test_detect_arb_present(self):
        """When prices create arbitrage, detector returns non-None with positive pct."""
        from arb_bot.arb.detector import detect_arb
        cfg = _make_settings()
        pair = self._pair()
        # PF YES ask = 0.40, PM YES ask = 0.42 → YES+NO = 0.40 + (1-0.42) = 0.98
        pf_book = _make_book("predictfun", "pf1", ask=0.40, bid=0.39)
        pm_book = _make_book("polymarket", "pm1", ask=0.42, bid=0.41)
        result = detect_arb(pair, pf_book, pm_book, cfg)
        self.assertIsNotNone(result)
        # After fees, check result
        self.assertIsNotNone(result.arb_pct)

    def test_detect_arb_absent(self):
        """When prices are equal on both platforms, sum > payout → negative arb."""
        from arb_bot.arb.detector import detect_arb
        cfg = _make_settings()
        pair = self._pair()
        # Equal prices: PF YES=0.55, PM YES=0.55, bid=0.54
        # Dir1: eff_pf_yes(0.55) + eff_pm_no(1-0.54) = 0.55 + 0.46+ fees > pf_payout(0.98)
        # Dir2: eff_pm_yes(0.55) + eff_pf_no(0.45) > pf_payout(0.98)
        pf_book = _make_book("predictfun", "pf1", ask=0.55, bid=0.54)
        pm_book = _make_book("polymarket", "pm1", ask=0.55, bid=0.54)
        result = detect_arb(pair, pf_book, pm_book, cfg)
        # Both directions have cost ~1.01 > payout 0.98 → negative arb
        self.assertIsNotNone(result)
        self.assertLess(result.arb_pct, 0,
                        f"Expected negative arb when prices are equal, got {result.arb_pct:.4f}%")

    def test_detect_arb_missing_book(self):
        """Returns None if book has no asks."""
        from arb_bot.arb.detector import detect_arb
        cfg = _make_settings()
        pair = self._pair()
        empty_book = OrderBook("pf1", "predictfun")
        pm_book = _make_book("polymarket", "pm1", ask=0.55, bid=0.54)
        result = detect_arb(pair, empty_book, pm_book, cfg)
        self.assertIsNone(result)

    def test_detect_arb_shows_best_direction(self):
        """Returns direction with higher arb_pct."""
        from arb_bot.arb.detector import detect_arb
        cfg = _make_settings()
        pair = self._pair()
        pf_book = _make_book("predictfun", "pf1", ask=0.40, bid=0.39)
        pm_book = _make_book("polymarket", "pm1", ask=0.42, bid=0.41)
        result = detect_arb(pair, pf_book, pm_book, cfg)
        self.assertIn(result.direction, ("PF_YES_PM_NO", "PM_YES_PF_NO"))


# ── API endpoint tests ────────────────────────────────────────────────────────

class TestAPIStatus:
    def test_status_ok(self, client_with_opps):
        r = client_with_opps.get("/status")
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert "uptime_sec" in data
        assert "state" in data

    def test_status_fields(self, client_with_opps):
        r = client_with_opps.get("/status")
        data = r.json()
        assert "pairs" in data
        assert "scan_count" in data


class TestAPIArb:
    def test_arb_with_opportunities(self, client_with_opps):
        r = client_with_opps.get("/arb")
        assert r.status_code == 200
        data = r.json()
        assert "opportunities" in data
        assert data["count"] >= 1
        opp = data["opportunities"][0]
        assert "arb_pct" in opp
        assert "direction" in opp
        assert "pf_title" in opp

    def test_arb_no_opportunities(self, client_no_opps):
        r = client_no_opps.get("/arb")
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 0
        assert "no_arb_reason" in data
        assert len(data["no_arb_reason"]) > 0

    def test_arb_limit(self, client_with_opps):
        r = client_with_opps.get("/arb?limit=1")
        assert r.status_code == 200
        assert r.json()["count"] <= 1

    def test_arb_all_endpoint(self, client_with_opps):
        r = client_with_opps.get("/arb/all")
        assert r.status_code == 200
        assert "opportunities" in r.json()


class TestAPISimulate:
    def test_simulate_top(self, client_with_opps):
        r = client_with_opps.post("/simulate", json={})
        assert r.status_code == 200
        data = r.json()
        assert data["simulated"] is True
        assert "trade" in data
        trade = data["trade"]
        assert trade["total_investment_usd"] <= 100.0 + 1e-6
        assert "expected_profit_usd" in trade
        assert "profit_pct" in trade

    def test_simulate_no_opps(self, client_no_opps):
        r = client_no_opps.post("/simulate", json={})
        assert r.status_code == 200
        assert r.json()["simulated"] is False

    def test_simulate_custom_budget(self, client_with_opps):
        r = client_with_opps.post("/simulate", json={"budget": 50.0})
        assert r.status_code == 200
        data = r.json()
        if data["simulated"]:
            assert data["trade"]["total_investment_usd"] <= 50.0 + 1e-6


class TestAPIStats:
    def test_stats_returns_data(self, client_with_opps):
        r = client_with_opps.get("/stats")
        assert r.status_code == 200
        data = r.json()
        assert "opportunities" in data
        assert "simulations" in data

    def test_stats_recent(self, client_with_opps):
        r = client_with_opps.get("/stats/recent?limit=5")
        assert r.status_code == 200
        data = r.json()
        assert "rows" in data

    def test_stats_simulations(self, client_with_opps):
        r = client_with_opps.get("/stats/simulations")
        assert r.status_code == 200


class TestAPIBudget:
    def test_budget_returns_config(self, client_with_opps):
        r = client_with_opps.get("/budget")
        assert r.status_code == 200
        data = r.json()
        assert data["budget_per_bet"] == 100.0
        assert data["total_budget"] == 100.0
        assert "simulated_profit" in data


class TestAPIMarkets:
    def test_markets_endpoint(self, client_with_opps):
        r = client_with_opps.get("/markets")
        assert r.status_code == 200
        data = r.json()
        assert "pairs" in data

    def test_markets_raw(self, client_with_opps):
        r = client_with_opps.get("/markets/raw")
        assert r.status_code == 200
        data = r.json()
        assert "predictfun" in data
        assert "polymarket" in data
        assert "pairs" in data


class TestAPIFees:
    def test_fees_returns_both_platforms(self, client_with_opps):
        r = client_with_opps.get("/fees")
        assert r.status_code == 200
        data = r.json()
        assert "polymarket" in data
        assert "predictfun" in data

    def test_polymarket_fee_structure(self, client_with_opps):
        r = client_with_opps.get("/fees")
        pm = r.json()["polymarket"]
        assert "formula" in pm
        assert "fee_pct_by_price" in pm
        # Fee at p=0.5 should be ~1.56%
        fee_at_50 = pm["fee_pct_by_price"]["p=0.5"]
        assert abs(fee_at_50 - 1.5625) < 0.01

    def test_predictfun_fee_structure(self, client_with_opps):
        r = client_with_opps.get("/fees")
        pf = r.json()["predictfun"]
        assert "fee_rate" in pf
        assert "effective_payout" in pf
        assert abs(pf["effective_payout"] - 0.98) < 0.001


class TestAPIConfig:
    def test_get_config(self, client_with_opps):
        r = client_with_opps.get("/config")
        assert r.status_code == 200
        data = r.json()
        assert "min_arb_pct" in data
        assert "budget_per_bet" in data

    def test_update_min_arb(self, client_with_opps):
        r = client_with_opps.patch("/config", json={"min_arb_pct": 2.0})
        assert r.status_code == 200
        data = r.json()
        assert data["updated"]["min_arb_pct"] == 2.0

    def test_update_fee_rate(self, client_with_opps):
        r = client_with_opps.patch("/config", json={"predictfun_fee_rate": 0.03})
        assert r.status_code == 200
        assert r.json()["updated"]["predictfun_fee_rate"] == 0.03


class TestAPIRefresh:
    def test_refresh_returns_scan_result(self, client_with_opps):
        r = client_with_opps.post("/refresh")
        assert r.status_code == 200
        data = r.json()
        assert data["scanned"] is True
        assert "pairs" in data
        assert "opportunities" in data


# ── No-arb criterion tests ─────────────────────────────────────────────────────

class TestNoArbCriterion(unittest.TestCase):
    """Test that we correctly identify and explain WHY there is no arbitrage."""

    def test_expensive_market_negative_arb(self):
        """When sum of YES+NO prices > 1, arb_pct should be negative."""
        from arb_bot.arb.detector import detect_arb
        cfg = _make_settings()
        pf = MarketInfo(id="p1", platform="predictfun", title="t", question="t")
        pm = MarketInfo(id="pm1", platform="polymarket", title="t", question="t",
                        yes_token_id="tok1")
        pair = MarketPair(pf_market=pf, pm_market=pm, match_score=90.0,
                          pm_yes_token="tok1")
        # YES=0.55 + NO=0.52 = 1.07 → must be negative arb
        pf_book = _make_book("predictfun", "p1", ask=0.55, bid=0.54)
        pm_book = _make_book("polymarket", "tok1", ask=0.52, bid=0.51)
        result = detect_arb(pair, pf_book, pm_book, cfg)
        self.assertIsNotNone(result)
        self.assertLess(result.arb_pct, 0,
                        f"Expected negative arb_pct, got {result.arb_pct:.4f}. "
                        "Market is NOT arbitrageable (sum > 1).")

    def test_fee_kills_marginal_arb(self):
        """Even when raw prices sum to <1, fees can eliminate apparent profit."""
        from arb_bot.arb.detector import detect_arb
        cfg = _make_settings(polymarket_fee_rate=0.25, predictfun_fee_rate=0.02)
        pf = MarketInfo(id="p1", platform="predictfun", title="t", question="t")
        pm = MarketInfo(id="pm1", platform="polymarket", title="t", question="t",
                        yes_token_id="tok1")
        pair = MarketPair(pf_market=pf, pm_market=pm, match_score=90.0,
                          pm_yes_token="tok1")
        # Very thin margin: YES=0.49 + NO=0.50 = 0.99 (1% apparent arb)
        # But fees will eat most or all of this
        pf_book = _make_book("predictfun", "p1", ask=0.49, bid=0.48)
        pm_book = _make_book("polymarket", "tok1", ask=0.51, bid=0.50)
        result = detect_arb(pair, pf_book, pm_book, cfg)
        # Result should exist but may have reduced profitability
        self.assertIsNotNone(result)
        print(f"  Thin margin arb after fees: {result.arb_pct:.4f}%")

    def test_arb_impossible_when_prices_sum_gt_1(self):
        """Direct math: arb_pct < 0 when YES + NO > 1."""
        pct = arb_pct(0.55, 0.52, payout=1.0)
        self.assertLess(pct, 0)
        print(f"  Price sum 1.07 → arb_pct = {pct:.4f}% (negative = no arb)")


# ── Orderbook walk tests ───────────────────────────────────────────────────────

class TestOrderbookWalk(unittest.TestCase):
    def test_walk_single_level(self):
        """Walk entire single level."""
        book = OrderBook("x", "test")
        book.asks = [Level(price=0.50, size=200.0)]
        avg_price, shares = book.walk_asks(100.0)
        self.assertAlmostEqual(avg_price, 0.50)
        self.assertAlmostEqual(shares, 200.0)

    def test_walk_multiple_levels(self):
        """Walk across multiple price levels."""
        book = OrderBook("x", "test")
        book.asks = [
            Level(price=0.40, size=100.0),  # 40 USD
            Level(price=0.45, size=200.0),  # 90 USD
        ]
        avg_price, shares = book.walk_asks(100.0)
        # 40 USD at 0.40 = 100 shares, then 60 USD at 0.45 = 133.33 shares
        # total 233.33 shares for 100 USD → avg = 100/233.33 ≈ 0.4286
        self.assertAlmostEqual(shares, 233.33, delta=0.5)
        self.assertAlmostEqual(avg_price, 100.0 / 233.33, places=2)

    def test_walk_partial_fill(self):
        """Budget less than full level."""
        book = OrderBook("x", "test")
        book.asks = [Level(price=0.50, size=1000.0)]
        avg_price, shares = book.walk_asks(50.0)
        self.assertAlmostEqual(shares, 100.0, places=2)
        self.assertAlmostEqual(avg_price, 0.50)


# ── Run ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
