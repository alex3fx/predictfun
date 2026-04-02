"""Fee calculations for Polymarket and predict.fun."""
from __future__ import annotations

from arb_bot.config import Settings


# ── Polymarket fees ───────────────────────────────────────────────────────────
# Formula: fee_per_share = fee_rate * (p * (1-p))^fee_exp
# Only applies to crypto markets (BTC/ETH/SOL/XRP).
# For non-crypto markets, fees are typically 0.

def polymarket_fee_per_share(price: float, cfg: Settings) -> float:
    """Return fee per share for a Polymarket YES/NO token at given price."""
    if not (0 < price < 1):
        return 0.0
    inner = price * (1 - price)
    return cfg.polymarket_fee_rate * (inner ** cfg.polymarket_fee_exponent)


def polymarket_effective_ask(ask_price: float, cfg: Settings) -> float:
    """
    Effective cost per share when buying at `ask_price` on Polymarket.

    fee is deducted from shares received:
        shares_received = amount_paid / (ask_price / (1 - fee))
        effective_price = ask_price / (1 - fee_per_share)
    """
    fee = polymarket_fee_per_share(ask_price, cfg)
    denom = 1.0 - fee
    if denom <= 0:
        return ask_price
    return ask_price / denom


def polymarket_effective_bid(bid_price: float, cfg: Settings) -> float:
    """
    Effective proceeds per share when selling at `bid_price` on Polymarket.

        proceeds = bid_price - fee_per_usd
    where fee_per_usd = bid_price * fee_per_share / bid_price ≈ fee_per_share
    """
    fee = polymarket_fee_per_share(bid_price, cfg)
    return max(0.0, bid_price - fee)


# ── Predict.fun fees ──────────────────────────────────────────────────────────
# Taker-only settlement model: fee charged on winning side at resolution.
# Effective payout when position wins = 1 - fee_rate.
# No upfront per-share fee on the ask price itself.

def predictfun_effective_ask(ask_price: float, cfg: Settings) -> float:
    """
    Effective cost per share on predict.fun.
    No upfront fee; price is the raw ask price.
    """
    return ask_price  # no per-trade fee


def predictfun_effective_payout(cfg: Settings) -> float:
    """
    Effective payout per share when position resolves YES.
    = 1 - settlement_fee_rate
    """
    return 1.0 - cfg.predictfun_fee_rate


# ── Arbitrage profit ──────────────────────────────────────────────────────────

def arb_profit(
    side_a_ask: float,
    side_b_ask: float,
    side_a_payout: float = 1.0,
    side_b_payout: float = 1.0,
) -> float:
    """
    Profit (per $1 invested) from buying complementary sides.

    Buy YES on platform A and NO on platform B (or vice versa):
        cost = side_a_ask + side_b_ask
        payout = side_a_payout   (one of the two must resolve)
        profit = payout - cost    (one side always wins)

    For a pure binary market: side_a_payout = side_b_payout = 1.0
    exactly one resolves → payout = 1.0 total

    Returns profit in dollars (positive = arbitrage exists).
    """
    return (side_a_payout + side_b_payout) / 2 - (side_a_ask + side_b_ask) / 2


def arb_pct(yes_cost: float, no_cost: float, payout: float = 1.0) -> float:
    """
    Arbitrage profit as percentage of investment.
        arb% = (payout - yes_cost - no_cost) / (yes_cost + no_cost) * 100
    """
    total = yes_cost + no_cost
    if total <= 0:
        return 0.0
    return (payout - total) / total * 100.0


def simulate_trade(
    yes_cost: float,   # effective cost per share for YES side
    no_cost: float,    # effective cost per share for NO side
    budget: float,     # total USD available
) -> dict:
    """
    Simulate buying YES+NO position with given budget.
    Allocate budget proportionally to ensure even exposure.

    Returns dict with trade details.
    """
    total_cost = yes_cost + no_cost
    if total_cost <= 0 or total_cost >= 1.0:
        return {}

    # Split budget proportionally so we buy the same number of shares on each side
    shares = budget / total_cost
    yes_investment = yes_cost * shares
    no_investment = no_cost * shares

    profit = (1.0 - total_cost) * shares

    return {
        "shares": shares,
        "yes_investment": yes_investment,
        "no_investment": no_investment,
        "total_investment": yes_investment + no_investment,
        "expected_profit": profit,
        "profit_pct": (profit / (yes_investment + no_investment)) * 100,
    }
