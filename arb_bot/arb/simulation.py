"""
Long-running arbitrage simulation engine.

Lifecycle of a SimPosition:
  OPEN  → monitor both books every scan
  EXIT_PROFIT → close early when orderbook profit > threshold
  CLAIMED → market resolved, payout at 1.0 (winner) or 0.0 (loser)
  EXPIRED → market closed, no resolution data
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from arb_bot.arb.fees import (
    polymarket_effective_ask,
    polymarket_effective_bid,
    predictfun_effective_ask,
    predictfun_effective_payout,
)
from arb_bot.config import Settings
from arb_bot.feeds.state import OrderBook, SharedState

log = logging.getLogger(__name__)

# ── Budget ────────────────────────────────────────────────────────────────────
SIM_BUDGET_PER_SIDE = 5000.0   # $5000 per platform side
SIM_BUDGET_PER_MARKET = 100.0  # $100 max per single market


class ExitReason(str, Enum):
    PROFIT   = "profit"    # sold early — arb profit realized
    CLAIM    = "claim"     # market resolved — winner claimed
    EXPIRED  = "expired"   # market closed, no resolution
    MANUAL   = "manual"    # forced exit


@dataclass
class SimPosition:
    """One virtual arb pair: YES on one platform + NO on the other."""
    id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])

    # ── Identity ──────────────────────────────────────────────
    pf_market_id: str = ""
    pm_token_id: str = ""
    pf_title: str = ""
    direction: str = ""     # PF_YES_PM_NO | PM_YES_PF_NO
    coin: str = ""          # BTC/ETH/SOL/XRP

    # ── Entry ─────────────────────────────────────────────────
    entry_ts: float = field(default_factory=time.time)
    yes_platform: str = ""  # "predictfun" | "polymarket"
    yes_token_id: str = ""
    no_platform: str = ""
    no_token_id: str = ""

    # Entry effective prices (after fees)
    yes_entry_price: float = 0.0
    no_entry_price: float = 0.0

    # Entry arb metrics
    entry_arb_pct: float = 0.0
    entry_payout: float = 0.0     # pf_payout (< 1.0)

    # Budget allocation
    budget: float = SIM_BUDGET_PER_MARKET
    yes_investment: float = 0.0
    no_investment: float = 0.0
    yes_shares: float = 0.0
    no_shares: float = 0.0

    # ── Exit ──────────────────────────────────────────────────
    status: str = "open"    # open | closed
    exit_ts: Optional[float] = None
    exit_reason: Optional[str] = None
    yes_exit_price: float = 0.0
    no_exit_price: float = 0.0
    pnl_usd: float = 0.0
    pnl_pct: float = 0.0

    def total_cost(self) -> float:
        return self.yes_investment + self.no_investment

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "pf_market_id": self.pf_market_id,
            "pm_token_id": self.pm_token_id,
            "pf_title": self.pf_title,
            "direction": self.direction,
            "coin": self.coin,
            "entry_ts": self.entry_ts,
            "yes_platform": self.yes_platform,
            "no_platform": self.no_platform,
            "yes_entry_price": round(self.yes_entry_price, 6),
            "no_entry_price": round(self.no_entry_price, 6),
            "entry_arb_pct": round(self.entry_arb_pct, 4),
            "budget": self.budget,
            "yes_investment": round(self.yes_investment, 4),
            "no_investment": round(self.no_investment, 4),
            "yes_shares": round(self.yes_shares, 4),
            "no_shares": round(self.no_shares, 4),
            "status": self.status,
            "exit_ts": self.exit_ts,
            "exit_reason": self.exit_reason,
            "yes_exit_price": round(self.yes_exit_price, 6),
            "no_exit_price": round(self.no_exit_price, 6),
            "pnl_usd": round(self.pnl_usd, 6),
            "pnl_pct": round(self.pnl_pct, 4),
        }


class SimBudgetTracker:
    """Tracks virtual capital allocation per platform side."""

    def __init__(self, budget_per_side: float = SIM_BUDGET_PER_SIDE):
        self.budget_per_side = budget_per_side
        self._pf_used: float = 0.0
        self._pm_used: float = 0.0

    def can_open(self, yes_platform: str, yes_inv: float, no_inv: float) -> bool:
        if yes_platform == "predictfun":
            pf_inv, pm_inv = yes_inv, no_inv
        else:
            pm_inv, pf_inv = yes_inv, no_inv
        return (
            (self._pf_used + pf_inv) <= self.budget_per_side and
            (self._pm_used + pm_inv) <= self.budget_per_side
        )

    def allocate(self, yes_platform: str, yes_inv: float, no_inv: float) -> None:
        if yes_platform == "predictfun":
            self._pf_used += yes_inv
            self._pm_used += no_inv
        else:
            self._pm_used += yes_inv
            self._pf_used += no_inv

    def release(self, yes_platform: str, yes_inv: float, no_inv: float) -> None:
        if yes_platform == "predictfun":
            self._pf_used = max(0, self._pf_used - yes_inv)
            self._pm_used = max(0, self._pm_used - no_inv)
        else:
            self._pm_used = max(0, self._pm_used - yes_inv)
            self._pf_used = max(0, self._pf_used - no_inv)

    def snapshot(self) -> dict:
        return {
            "pf_used": round(self._pf_used, 2),
            "pm_used": round(self._pm_used, 2),
            "pf_available": round(self.budget_per_side - self._pf_used, 2),
            "pm_available": round(self.budget_per_side - self._pm_used, 2),
            "budget_per_side": self.budget_per_side,
        }


class SimEngine:
    """
    Opens, monitors and closes virtual arbitrage positions.

    Opening:
        - Buy YES on platform A at current ask + fees
        - Buy NO on platform B at current ask + fees
        - Use orderbook walk to simulate real fill price

    Monitoring (called every scan):
        - For each open position, check current bids
        - Compute current_pnl using effective exit prices
        - If current_pnl > entry_arb_pct * 0.5 → exit early (profit)
        - If market resolved → claim at 1.0/0.0

    Closing:
        - Record exit prices, compute final P&L
        - Release budget, persist to ClickHouse
    """

    def __init__(self, state: SharedState, cfg: Settings, db=None):
        self._state = state
        self._cfg = cfg
        self._db = db
        self._positions: dict[str, SimPosition] = {}   # id → pos
        self._open_market_ids: set[str] = set()        # pf_market_id already open
        self.budget = SimBudgetTracker(
            budget_per_side=getattr(cfg, "sim_budget_per_side", SIM_BUDGET_PER_SIDE)
        )

    # ── Properties ────────────────────────────────────────────

    @property
    def open_positions(self) -> list[SimPosition]:
        return [p for p in self._positions.values() if p.status == "open"]

    @property
    def closed_positions(self) -> list[SimPosition]:
        return [p for p in self._positions.values() if p.status == "closed"]

    # ── Open ──────────────────────────────────────────────────

    async def try_open(self, opp) -> Optional[SimPosition]:
        """
        Try to open a virtual position for this opportunity.
        Returns position if opened, None if budget exceeded or already open.
        """
        if opp.pf_market_id in self._open_market_ids:
            return None  # already have a position for this market

        budget = min(SIM_BUDGET_PER_MARKET, self._cfg.budget_per_bet)
        total_cost = opp.eff_yes_cost + opp.eff_no_cost
        if total_cost <= 0 or total_cost >= 1.0:
            return None

        shares = budget / total_cost
        yes_inv = opp.eff_yes_cost * shares
        no_inv  = opp.eff_no_cost  * shares

        if opp.direction == "PF_YES_PM_NO":
            yes_platform = "predictfun"
            no_platform  = "polymarket"
            yes_token    = opp.pf_market_id
            no_token     = opp.pm_token_id
        else:
            yes_platform = "polymarket"
            no_platform  = "predictfun"
            yes_token    = opp.pm_token_id
            no_token     = opp.pf_market_id

        if not self.budget.can_open(yes_platform, yes_inv, no_inv):
            return None

        from arb_bot.arb.crypto_filter import detect_coin
        coin = detect_coin(opp.pf_title) or detect_coin(opp.pm_title) or ""

        pos = SimPosition(
            pf_market_id=opp.pf_market_id,
            pm_token_id=opp.pm_token_id,
            pf_title=opp.pf_title,
            direction=opp.direction,
            coin=coin,
            yes_platform=yes_platform,
            yes_token_id=yes_token,
            no_platform=no_platform,
            no_token_id=no_token,
            yes_entry_price=opp.eff_yes_cost,
            no_entry_price=opp.eff_no_cost,
            entry_arb_pct=opp.arb_pct,
            entry_payout=opp.pf_payout,
            budget=budget,
            yes_investment=yes_inv,
            no_investment=no_inv,
            yes_shares=shares,
            no_shares=shares,
        )

        self.budget.allocate(yes_platform, yes_inv, no_inv)
        self._positions[pos.id] = pos
        self._open_market_ids.add(opp.pf_market_id)

        log.info(
            f"SIM OPEN {pos.id} | {pos.pf_title[:50]} | dir={pos.direction} "
            f"arb={opp.arb_pct:+.3f}% cost={total_cost:.4f} budget=${budget:.0f}"
        )

        if self._db:
            self._db.upsert_sim_position(pos)

        return pos

    # ── Monitor ───────────────────────────────────────────────

    async def check_exits(self) -> list[SimPosition]:
        """
        Check all open positions for exit conditions.
        Returns list of positions that were closed.
        """
        closed = []
        for pos in list(self.open_positions):
            result = await self._evaluate_exit(pos)
            if result:
                closed.append(result)
        return closed

    async def _evaluate_exit(self, pos: SimPosition) -> Optional[SimPosition]:
        """
        Exit conditions:
        1. Profit exit: current sell price - entry cost > min_profit_threshold
        2. Market resolved: claim at 1.0/0.0
        """
        yes_book = await self._state.get_book(pos.yes_platform, pos.yes_token_id)
        no_book  = await self._state.get_book(pos.no_platform,  pos.no_token_id)

        if yes_book is None or no_book is None:
            return None

        # Current best bid (sell price) for each side, after fees
        yes_bid = yes_book.best_bid()
        no_bid  = no_book.best_bid()

        if yes_bid is None or no_bid is None:
            return None

        # Apply exit fees
        if pos.yes_platform == "polymarket":
            yes_eff_bid = polymarket_effective_bid(yes_bid, self._cfg)
        else:
            yes_eff_bid = yes_bid * pos.entry_payout  # PF: payout scaled

        if pos.no_platform == "polymarket":
            no_eff_bid = polymarket_effective_bid(no_bid, self._cfg)
        else:
            no_eff_bid = no_bid * pos.entry_payout

        # Current pnl if we sell now
        yes_proceeds = yes_eff_bid * pos.yes_shares
        no_proceeds  = no_eff_bid  * pos.no_shares
        total_cost   = pos.total_cost()
        current_pnl  = (yes_proceeds + no_proceeds) - total_cost
        current_pct  = (current_pnl / total_cost * 100) if total_cost > 0 else 0

        # Exit if current profit exceeds half the original arb
        # (conservative: don't wait for full payout, take profit early)
        exit_threshold = max(0.1, pos.entry_arb_pct * 0.5)
        if current_pct >= exit_threshold:
            return self._close_position(
                pos,
                yes_eff_bid, no_eff_bid,
                ExitReason.PROFIT,
                current_pnl, current_pct,
            )

        # Check market resolution (simple heuristic: price near 0 or 1)
        # predict.fun YES near 1.0 → market resolved YES
        # predict.fun YES near 0.0 → market resolved NO
        if pos.yes_platform == "predictfun":
            pf_yes_ask = yes_book.best_ask()
            if pf_yes_ask is not None:
                if pf_yes_ask >= 0.99:   # resolved YES
                    pf_payout = pos.entry_payout
                    pm_payout = 0.0  # NO side loses
                    return self._close_position(
                        pos, pf_payout, pm_payout,
                        ExitReason.CLAIM,
                        pos.yes_shares * pf_payout + pos.no_shares * pm_payout - total_cost,
                        (pos.yes_shares * pf_payout + pos.no_shares * pm_payout - total_cost) / total_cost * 100,
                    )
                elif pf_yes_ask <= 0.01:  # resolved NO
                    pm_payout = 1.0  # NO side wins
                    pf_payout = 0.0
                    return self._close_position(
                        pos, pf_payout, pm_payout,
                        ExitReason.CLAIM,
                        pos.yes_shares * pf_payout + pos.no_shares * pm_payout - total_cost,
                        (pos.yes_shares * pf_payout + pos.no_shares * pm_payout - total_cost) / total_cost * 100,
                    )

        return None

    def _close_position(
        self,
        pos: SimPosition,
        yes_exit: float,
        no_exit: float,
        reason: ExitReason,
        pnl: float,
        pnl_pct: float,
    ) -> SimPosition:
        pos.status = "closed"
        pos.exit_ts = time.time()
        pos.exit_reason = reason.value
        pos.yes_exit_price = yes_exit
        pos.no_exit_price  = no_exit
        pos.pnl_usd  = pnl
        pos.pnl_pct  = pnl_pct

        self.budget.release(pos.yes_platform, pos.yes_investment, pos.no_investment)
        self._open_market_ids.discard(pos.pf_market_id)

        log.info(
            f"SIM CLOSE {pos.id} | {reason.value} | "
            f"pnl=${pnl:+.4f} ({pnl_pct:+.3f}%) | {pos.pf_title[:50]}"
        )

        if self._db:
            self._db.upsert_sim_position(pos)

        return pos

    # ── Statistics ────────────────────────────────────────────

    def summary(self) -> dict:
        all_pos   = list(self._positions.values())
        open_pos  = [p for p in all_pos if p.status == "open"]
        closed    = [p for p in all_pos if p.status == "closed"]
        profitable = [p for p in closed if p.pnl_usd > 0]

        total_invested = sum(p.total_cost() for p in closed)
        total_pnl      = sum(p.pnl_usd for p in closed)
        unrealized     = sum(
            # approximate: shares * 0.5 (mid) - cost
            p.total_cost() * (p.entry_arb_pct / 100)
            for p in open_pos
        )

        exits: dict[str, int] = {}
        for p in closed:
            exits[p.exit_reason or "unknown"] = exits.get(p.exit_reason or "unknown", 0) + 1

        return {
            "open": len(open_pos),
            "closed": len(closed),
            "total": len(all_pos),
            "total_invested_usd": round(total_invested, 2),
            "total_pnl_usd": round(total_pnl, 4),
            "unrealized_usd": round(unrealized, 4),
            "pnl_pct": round(total_pnl / total_invested * 100, 4) if total_invested > 0 else 0,
            "win_rate": round(len(profitable) / len(closed) * 100, 1) if closed else 0,
            "wins": len(profitable),
            "losses": len(closed) - len(profitable),
            "exits_by_reason": exits,
            "budget": self.budget.snapshot(),
        }

    def get_open_positions(self) -> list[dict]:
        return [p.to_dict() for p in self.open_positions]

    def get_closed_positions(self, limit: int = 20) -> list[dict]:
        closed = sorted(self.closed_positions, key=lambda p: -(p.exit_ts or 0))
        return [p.to_dict() for p in closed[:limit]]

    def reset(self) -> None:
        """Clear all positions and reset budget tracker."""
        self._positions.clear()
        self._open_market_ids.clear()
        self.budget = SimBudgetTracker(
            budget_per_side=getattr(self._cfg, "sim_budget_per_side", SIM_BUDGET_PER_SIDE)
        )
        log.info("SimEngine reset: all positions cleared")


