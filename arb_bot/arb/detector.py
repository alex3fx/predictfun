"""Arbitrage detector: finds opportunities across matched market pairs."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Optional

from arb_bot.arb.fees import (
    arb_pct,
    polymarket_effective_ask,
    polymarket_effective_bid,
    predictfun_effective_ask,
    predictfun_effective_payout,
    simulate_trade,
)
from arb_bot.arb.matcher import MarketPair
from arb_bot.config import Settings
from arb_bot.feeds.state import OrderBook, SharedState

log = logging.getLogger(__name__)


@dataclass
class ArbOpportunity:
    """A detected arbitrage opportunity between predict.fun and Polymarket."""

    # Market identifiers
    pf_market_id: str
    pm_token_id: str
    pf_title: str
    pm_title: str
    match_score: float

    # Direction: which platform to buy YES on, which to buy NO
    # "PF_YES_PM_NO": buy YES on predict.fun, NO on polymarket
    # "PM_YES_PF_NO": buy YES on polymarket, NO on predict.fun
    direction: str

    # Raw prices (before fees)
    pf_yes_ask: float
    pm_yes_ask: float
    pm_yes_bid: float  # used to derive NO ask (1 - bid)

    # Effective prices (after fees)
    eff_yes_cost: float     # cost for the YES side
    eff_no_cost: float      # cost for the NO side

    # Payout (predict.fun reduces payout by settlement fee)
    pf_payout: float        # = 1 - pf_fee_rate if PF is the YES side, else 1.0

    # Profit metrics
    arb_pct: float          # profit % of investment
    arb_usd_per_100: float  # profit in $ on $100 total budget

    # Simulation with $100 budget
    sim: dict = field(default_factory=dict)

    # Orderbook depth
    pf_ask_depth: float = 0.0
    pm_ask_depth: float = 0.0

    # Timestamp
    ts: float = field(default_factory=time.time)

    def is_valid(self, min_pct: float) -> bool:
        return self.arb_pct >= min_pct

    def summary_line(self) -> str:
        """One-line summary for Telegram."""
        return (
            f"{self.direction} | arb={self.arb_pct:+.2f}% "
            f"| pf={self.pf_yes_ask:.3f} pm={self.pm_yes_ask:.3f} "
            f"| score={self.match_score:.0f}"
        )


MIN_SIDE_COST  = 0.04   # reject any side costing < 4¢ (near-resolved market)
MAX_SPREAD_PF  = 0.05   # max acceptable PF YES bid-ask spread for implied NO
MAX_SPREAD_PM  = 0.10   # max acceptable PM YES bid-ask spread for implied NO
MIN_DEPTH_USD  = 5.0    # min $5 depth on each book
MAX_VALID_ARB  = 30.0   # sanity cap: real arb is unlikely to exceed 30%


def detect_arb(
    pair: MarketPair,
    pf_book: OrderBook,
    pm_book: OrderBook,
    cfg: Settings,
) -> Optional[ArbOpportunity]:
    """
    Check one market pair for arbitrage.

    We check both directions:
    1. Buy YES on predict.fun + NO on polymarket
    2. Buy YES on polymarket + NO on predict.fun

    Returns the best opportunity (if above 0) or None.
    """
    pf_ask = pf_book.best_ask()
    pf_bid = pf_book.best_bid()
    pm_ask = pm_book.best_ask()
    pm_bid = pm_book.best_bid()

    if pf_ask is None or pf_bid is None or pm_ask is None or pm_bid is None:
        return None
    if not (0 < pf_ask < 1) or not (0 < pm_ask < 1):
        return None

    # Crossed book check
    if pf_bid >= pf_ask or pm_bid >= pm_ask:
        return None

    # Minimum orderbook depth on each side
    pf_depth = sum(l.price * l.size for l in pf_book.asks[:5])
    pm_depth = sum(l.price * l.size for l in pm_book.asks[:5])
    if pf_depth < MIN_DEPTH_USD or pm_depth < MIN_DEPTH_USD:
        return None

    pf_payout = predictfun_effective_payout(cfg)

    # ── Direction 1: YES on PF, NO on PM ─────────────────────
    # PM NO ask ≈ 1 - PM YES bid  (valid because Polymarket YES+NO=1 on-chain)
    # Only use this approximation when PM spread is tight enough.
    pm_spread = pm_ask - pm_bid
    if pm_spread <= MAX_SPREAD_PM:
        pm_no_ask_approx = 1.0 - pm_bid
        eff_pf_yes = predictfun_effective_ask(pf_ask, cfg)
        eff_pm_no  = polymarket_effective_ask(pm_no_ask_approx, cfg)
        if eff_pf_yes >= MIN_SIDE_COST and eff_pm_no >= MIN_SIDE_COST:
            total_cost_1 = eff_pf_yes + eff_pm_no
            pct1 = (pf_payout - total_cost_1) / total_cost_1 * 100 if total_cost_1 > 0 else -100.0
        else:
            pct1 = -100.0
            pm_no_ask_approx = 1.0 - pm_bid
            eff_pf_yes = predictfun_effective_ask(pf_ask, cfg)
            eff_pm_no  = polymarket_effective_ask(pm_no_ask_approx, cfg)
    else:
        pct1 = -100.0
        pm_no_ask_approx = 1.0 - pm_bid
        eff_pf_yes = predictfun_effective_ask(pf_ask, cfg)
        eff_pm_no  = polymarket_effective_ask(pm_no_ask_approx, cfg)

    # ── Direction 2: YES on PM, NO on PF ─────────────────────
    # PF NO ask ≈ 1 - PF YES bid
    # This approximation is ONLY valid when PF YES spread is tight —
    # a wide spread means the bid is unreliable and implied NO is fictional.
    pf_spread = pf_ask - pf_bid
    eff_pm_yes = polymarket_effective_ask(pm_ask, cfg)
    if pf_spread <= MAX_SPREAD_PF:
        pf_no_ask = 1.0 - pf_bid
        eff_pf_no = predictfun_effective_ask(pf_no_ask, cfg)
        if eff_pm_yes >= MIN_SIDE_COST and eff_pf_no >= MIN_SIDE_COST:
            total_cost_2 = eff_pm_yes + eff_pf_no
            pct2 = (pf_payout - total_cost_2) / total_cost_2 * 100 if total_cost_2 > 0 else -100.0
        else:
            pct2 = -100.0
            pf_no_ask = 1.0 - pf_bid
            eff_pf_no = predictfun_effective_ask(pf_no_ask, cfg)
    else:
        pct2 = -100.0
        pf_no_ask = 1.0 - pf_bid
        eff_pf_no = predictfun_effective_ask(pf_no_ask, cfg)

    # Pick best direction
    if pct1 >= pct2:
        best_pct = pct1
        direction = "PF_YES_PM_NO"
        yes_cost = eff_pf_yes
        no_cost = eff_pm_no
        raw_yes_ask = pf_ask
        raw_no_ask = pm_no_ask_approx
    else:
        best_pct = pct2
        direction = "PM_YES_PF_NO"
        yes_cost = eff_pm_yes
        no_cost = eff_pf_no
        raw_yes_ask = pm_ask
        raw_no_ask = pf_no_ask

    if best_pct <= -99:
        return None

    # Sanity cap: genuine arb rarely exceeds 30%; higher values signal bad data
    if best_pct > MAX_VALID_ARB:
        log.debug(
            f"Rejected implausible arb {best_pct:.1f}% for {pair.pf_market.id} "
            f"(pf_spread={pf_spread:.3f} pm_spread={pm_spread:.3f})"
        )
        return None

    sim = simulate_trade(yes_cost, no_cost, cfg.budget_per_bet)
    arb_usd = sim.get("expected_profit", 0) if sim else 0.0

    return ArbOpportunity(
        pf_market_id=pair.pf_market.id,
        pm_token_id=pair.pm_yes_token,
        pf_title=pair.pf_market.title[:80],
        pm_title=pair.pm_market.title[:80],
        match_score=pair.match_score,
        direction=direction,
        pf_yes_ask=pf_ask,
        pm_yes_ask=pm_ask,
        pm_yes_bid=pm_bid,
        eff_yes_cost=yes_cost,
        eff_no_cost=no_cost,
        pf_payout=pf_payout,
        arb_pct=best_pct,
        arb_usd_per_100=arb_usd,
        sim=sim,
        pf_ask_depth=pf_depth,
        pm_ask_depth=pm_depth,
    )


async def scan_all_pairs(
    pairs: list[MarketPair],
    state: SharedState,
    cfg: Settings,
) -> list[ArbOpportunity]:
    """
    Scan all matched pairs and return opportunities sorted by arb_pct desc.
    """
    opps: list[ArbOpportunity] = []

    for pair in pairs:
        pf_book = await state.get_book("predictfun", pair.pf_market.id)
        if pf_book is None:
            continue

        pm_token = pair.pm_yes_token
        if not pm_token:
            continue
        pm_book = await state.get_book("polymarket", pm_token)
        if pm_book is None:
            continue

        try:
            opp = detect_arb(pair, pf_book, pm_book, cfg)
        except Exception as e:
            log.debug(f"detect_arb error for {pair.pf_market.id}: {e}")
            continue

        if opp is not None:
            opps.append(opp)

    opps.sort(key=lambda o: -o.arb_pct)
    return opps
