"""Polymarket CLOB WebSocket + REST feed."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from typing import Optional

import aiohttp
import websockets

from arb_bot.config import Settings
from arb_bot.feeds.state import Level, MarketInfo, OrderBook, SharedState

log = logging.getLogger(__name__)

POLY_CLOB  = "https://clob.polymarket.com"
POLY_GAMMA = "https://gamma-api.polymarket.com"
POLY_WS    = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


def _parse_levels(raw: list) -> list[Level]:
    levels = []
    for item in raw:
        try:
            p = float(item["price"])
            s = float(item["size"])
            if s > 0:
                levels.append(Level(price=p, size=s))
        except (KeyError, ValueError, TypeError):
            pass
    return levels


def _build_book(token_id: str, data: dict) -> OrderBook:
    bids = sorted(_parse_levels(data.get("bids", [])), key=lambda l: -l.price)
    asks = sorted(_parse_levels(data.get("asks", [])), key=lambda l: l.price)
    return OrderBook(
        market_id=token_id,
        platform="polymarket",
        bids=bids,
        asks=asks,
        ts=float(data.get("timestamp", 0)),
    )


class PolymarketFeed:
    def __init__(self, state: SharedState, cfg: Settings):
        self._state = state
        self._cfg = cfg
        self._session: Optional[aiohttp.ClientSession] = None
        self._token_ids: list[str] = []
        self._stopping = False

    async def start(self) -> None:
        self._session = aiohttp.ClientSession()
        await self._load_markets()
        # REST bootstrap — сразу грузим книги для всех токенов
        asyncio.create_task(self._bootstrap_rest())
        # WS для инкрементальных обновлений
        asyncio.create_task(self._run_ws())
        log.info("PolymarketFeed started")

    async def stop(self) -> None:
        self._stopping = True
        if self._session:
            await self._session.close()

    # ── Market discovery (CLOB API) ───────────────────────────

    async def _load_markets(self) -> None:
        """
        Gamma API returns clobTokenIds only for CLOB-enabled markets (sorted by volume).
        These are the correct token IDs for /books and WebSocket.
        """
        markets: list[MarketInfo] = []
        offset = 0
        limit = min(100, self._cfg.match_max_markets)

        try:
            while len(markets) < self._cfg.match_max_markets:
                async with self._session.get(
                    f"{POLY_GAMMA}/markets",
                    params={
                        "active": "true",
                        "closed": "false",
                        "limit": limit,
                        "offset": offset,
                        "_order": "volume24hr",
                        "_sort": "desc",
                    },
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as r:
                    gdata = await r.json()

                items = gdata if isinstance(gdata, list) else gdata.get("data", [])
                if not items:
                    break

                for m in items:
                    clob_ids = m.get("clobTokenIds") or []
                    # Парсим строку если нужно
                    if isinstance(clob_ids, str):
                        try:
                            clob_ids = json.loads(clob_ids)
                        except Exception:
                            clob_ids = []

                    if not clob_ids:
                        continue  # только CLOB-рынки

                    yes_tid = clob_ids[0] if len(clob_ids) > 0 else None
                    no_tid  = clob_ids[1] if len(clob_ids) > 1 else None
                    question = m.get("question", "")

                    info = MarketInfo(
                        id=str(m.get("id", "")),
                        platform="polymarket",
                        title=question,
                        question=question,
                        yes_token_id=yes_tid,
                        no_token_id=no_tid,
                        status="OPEN" if m.get("active") else "CLOSED",
                        end_date=m.get("endDate"),
                    )
                    markets.append(info)
                    if yes_tid:
                        self._token_ids.append(yes_tid)

                offset += len(items)
                if len(items) < limit:
                    break

        except Exception as e:
            log.error(f"Gamma markets load failed: {e}")

        await self._state.set_markets("polymarket", markets)
        log.info(f"Loaded {len(markets)} Polymarket markets, {len(self._token_ids)} CLOB token IDs")

    # ── REST bootstrap ────────────────────────────────────────

    async def _bootstrap_rest(self) -> None:
        """Batch-fetch orderbooks via REST for all subscribed tokens."""
        if not self._token_ids:
            return
        log.info(f"REST bootstrap for {len(self._token_ids)} PM tokens...")
        await self.fetch_books_rest(self._token_ids)
        snap = await self._state.snapshot()
        log.info(f"REST bootstrap done: pm_books={snap['pm_books']}")

    async def fetch_books_rest(self, token_ids: list[str]) -> None:
        if not token_ids:
            return
        stored = 0
        try:
            for i in range(0, len(token_ids), 100):
                batch = token_ids[i:i + 100]
                payload = [{"token_id": t} for t in batch]
                async with self._session.post(
                    f"{POLY_CLOB}/books",
                    json=payload,
                    headers={"Content-Type": "application/json"},
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as r:
                    status = r.status
                    raw = await r.text()
                    try:
                        data = json.loads(raw)
                    except Exception:
                        data = []
                    log.info(f"PM REST batch {i//100+1}: HTTP={status} raw[:100]={raw[:100]}")

                items = data if isinstance(data, list) else []
                for item in items:
                    tid = item.get("asset_id") or item.get("token_id")
                    if not tid:
                        continue
                    book = _build_book(tid, item)
                    await self._state.update_book(book)
                    stored += 1

                await asyncio.sleep(0.3)

        except Exception as e:
            log.warning(f"Polymarket REST books failed: {e}", exc_info=True)
        log.info(f"fetch_books_rest: stored {stored} books into state")

    # ── WebSocket (incremental updates) ──────────────────────

    async def _run_ws(self) -> None:
        delay = 5.0
        while not self._stopping:
            try:
                await self._connect_ws()
                delay = 5.0
            except Exception as e:
                log.warning(f"Polymarket WS error: {e}")
            if not self._stopping:
                log.info(f"Polymarket WS reconnecting in {delay:.0f}s")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def _connect_ws(self) -> None:
        token_ids = list(self._token_ids)
        if not token_ids:
            await asyncio.sleep(30)
            return

        # Используем websockets (не aiohttp) — как в polymarket_bets.py
        async with websockets.connect(
            POLY_WS,
            ping_interval=20,
            max_size=10 * 1024 * 1024,
        ) as ws:
            # Подписка батчами по 100
            for i in range(0, len(token_ids), 100):
                batch = token_ids[i:i + 100]
                await ws.send(json.dumps({"type": "Market", "assets_ids": batch}))
                await asyncio.sleep(0.05)

            log.info(f"Polymarket WS subscribed to {len(token_ids)} tokens")

            async for raw in ws:
                if self._stopping:
                    break
                try:
                    if isinstance(raw, bytes):
                        raw = raw.decode()
                    if raw == "PONG":
                        continue
                    msgs = json.loads(raw)
                    if isinstance(msgs, dict):
                        msgs = [msgs]
                    for msg in msgs:
                        await self._handle_msg(msg)
                except Exception as e:
                    log.debug(f"PM WS parse: {e}")

    async def _handle_msg(self, data: dict) -> None:
        event = data.get("event_type", "")

        if event == "book":
            tid = data.get("asset_id")
            if not tid:
                return
            book = _build_book(tid, data)
            await self._state.update_book(book)

        elif event == "price_change":
            for ch in data.get("price_changes", []):
                tid = ch.get("asset_id")
                if not tid:
                    continue
                book = await self._state.get_book("polymarket", tid)
                if book is None:
                    continue
                price = float(ch.get("price", 0))
                size  = float(ch.get("size",  0))
                side  = ch.get("side", "")
                if side == "BUY":
                    book.bids = [l for l in book.bids if l.price != price]
                    if size > 0:
                        book.bids.append(Level(price=price, size=size))
                        book.bids.sort(key=lambda l: -l.price)
                elif side == "SELL":
                    book.asks = [l for l in book.asks if l.price != price]
                    if size > 0:
                        book.asks.append(Level(price=price, size=size))
                        book.asks.sort(key=lambda l: l.price)
                await self._state.update_book(book)
