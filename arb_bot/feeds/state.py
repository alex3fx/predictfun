"""Shared in-memory state for both feeds."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Level:
    price: float
    size: float


@dataclass
class OrderBook:
    """Live orderbook for one outcome (YES side)."""
    market_id: str        # platform-specific id
    platform: str         # "predictfun" | "polymarket"
    bids: list[Level] = field(default_factory=list)   # sorted desc
    asks: list[Level] = field(default_factory=list)   # sorted asc
    ts: float = 0.0

    def best_bid(self) -> Optional[float]:
        return self.bids[0].price if self.bids else None

    def best_ask(self) -> Optional[float]:
        return self.asks[0].price if self.asks else None

    def mid(self) -> Optional[float]:
        b, a = self.best_bid(), self.best_ask()
        if b and a:
            return (b + a) / 2
        return b or a

    def walk_asks(self, usd_amount: float) -> tuple[float, float]:
        """
        Walk the ask side to fill `usd_amount`.
        Returns (avg_price, shares_filled).
        """
        remaining = usd_amount
        total_shares = 0.0
        total_cost = 0.0
        for lvl in self.asks:
            if remaining <= 0:
                break
            available_usd = lvl.price * lvl.size
            take_usd = min(remaining, available_usd)
            shares = take_usd / lvl.price
            total_shares += shares
            total_cost += take_usd
            remaining -= take_usd
        if total_cost <= 0:
            return (self.best_ask() or 1.0, 0.0)
        return (total_cost / total_shares, total_shares)


@dataclass
class MarketInfo:
    """Metadata for a prediction market."""
    id: str
    platform: str
    title: str
    question: str
    yes_token_id: Optional[str] = None  # polymarket YES token
    no_token_id: Optional[str] = None
    status: str = "OPEN"
    end_date: Optional[str] = None


class SharedState:
    """Thread-safe shared state for all components."""

    def __init__(self):
        self._lock = asyncio.Lock()
        # platform -> market_id -> OrderBook
        self._books: dict[str, dict[str, OrderBook]] = {
            "predictfun": {},
            "polymarket": {},
        }
        # platform -> list[MarketInfo]
        self._markets: dict[str, list[MarketInfo]] = {
            "predictfun": [],
            "polymarket": [],
        }

    async def update_book(self, book: OrderBook) -> None:
        async with self._lock:
            self._books[book.platform][book.market_id] = book

    async def get_book(self, platform: str, market_id: str) -> Optional[OrderBook]:
        async with self._lock:
            return self._books[platform].get(market_id)

    async def get_all_books(self, platform: str) -> dict[str, OrderBook]:
        async with self._lock:
            return dict(self._books[platform])

    async def set_markets(self, platform: str, markets: list[MarketInfo]) -> None:
        async with self._lock:
            self._markets[platform] = markets

    async def get_markets(self, platform: str) -> list[MarketInfo]:
        async with self._lock:
            return list(self._markets[platform])

    async def snapshot(self) -> dict:
        async with self._lock:
            return {
                "pf_books": len(self._books["predictfun"]),
                "pm_books": len(self._books["polymarket"]),
                "pf_markets": len(self._markets["predictfun"]),
                "pm_markets": len(self._markets["polymarket"]),
            }
