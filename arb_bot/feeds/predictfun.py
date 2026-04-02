"""Predict.fun feed: REST for market discovery + WebSocket for orderbooks."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import suppress
from typing import Optional

import aiohttp

from arb_bot.config import Settings
from arb_bot.feeds.state import Level, MarketInfo, OrderBook, SharedState

log = logging.getLogger(__name__)

PF_API   = "https://api.predict.fun/v1"
PF_WS    = "wss://ws.predict.fun/ws"

# 240 RPM = 4 req/sec → min 0.26s between requests (с запасом)
_MIN_INTERVAL = 0.27
_WS_HEARTBEAT = 15.0   # сервер шлёт heartbeat каждые 15s
_REQ_ID = 0


def _next_req_id() -> int:
    global _REQ_ID
    _REQ_ID += 1
    return _REQ_ID


def _levels_from_list(raw: list) -> list[Level]:
    levels = []
    for item in raw:
        try:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                p, s = float(item[0]), float(item[1])
            elif isinstance(item, dict):
                p = float(item.get("price", 0))
                s = float(item.get("size", item.get("quantity", 0)))
            else:
                continue
            if s > 0:
                levels.append(Level(price=p, size=s))
        except (ValueError, TypeError):
            pass
    return levels


class PredictFunFeed:
    def __init__(self, state: SharedState, cfg: Settings):
        self._state = state
        self._cfg = cfg
        self._session: Optional[aiohttp.ClientSession] = None
        self._stopping = False
        self._market_ids: list[str] = []
        self._last_req = 0.0

    def _headers(self) -> dict:
        h = {"Accept": "application/json"}
        if self._cfg.predictfun_api_key:
            h["x-api-key"] = self._cfg.predictfun_api_key
        return h

    async def start(self) -> None:
        self._session = aiohttp.ClientSession(headers=self._headers())
        await self._load_markets()
        # WebSocket для ордербуков (публичный)
        asyncio.create_task(self._run_ws())
        # REST fallback для ордербуков если WS не поднялся
        asyncio.create_task(self._rest_poll_loop())
        log.info("PredictFunFeed started")

    async def stop(self) -> None:
        self._stopping = True
        if self._session:
            await self._session.close()

    # ── Rate-limited GET ──────────────────────────────────────

    async def _get(self, url: str, params: dict = None) -> Optional[dict]:
        """GET с соблюдением 240 RPM."""
        now = time.monotonic()
        wait = _MIN_INTERVAL - (now - self._last_req)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_req = time.monotonic()
        try:
            async with self._session.get(
                url, params=params, timeout=aiohttp.ClientTimeout(total=15)
            ) as r:
                if r.status not in (200, 206):
                    log.debug(f"PF GET {url} → {r.status}")
                    return None
                return await r.json()
        except Exception as e:
            log.debug(f"PF GET {url} error: {e}")
            return None

    # ── Market discovery ─────────────────────────────────────

    async def _load_markets(self) -> None:
        markets: list[MarketInfo] = []
        cursor = None
        fetched = 0
        limit = self._cfg.match_max_markets

        while fetched < limit:
            params = {"first": min(50, limit - fetched), "status": "OPEN"}
            if cursor:
                params["after"] = cursor

            data = await self._get(f"{PF_API}/markets", params)
            if not data:
                break

            items = data.get("data", [])
            if not items:
                break

            for m in items:
                info = self._parse_market(m)
                if info:
                    markets.append(info)
                    self._market_ids.append(info.id)

            cursor = data.get("cursor")
            fetched += len(items)
            if not cursor or len(items) < params["first"]:
                break

        await self._state.set_markets("predictfun", markets)
        log.info(f"PredictFun: loaded {len(markets)} markets")

    def _parse_market(self, m: dict) -> Optional[MarketInfo]:
        mid = str(m.get("id", ""))
        if not mid:
            return None
        status = m.get("tradingStatus", m.get("status", ""))
        if status not in ("OPEN", "MATCHING_NOT_ENABLED", ""):
            return None
        return MarketInfo(
            id=mid,
            platform="predictfun",
            title=m.get("title", m.get("question", "")),
            question=m.get("question", m.get("title", "")),
            status="OPEN",
            end_date=m.get("resolveAt", m.get("endDate")),
        )

    # ── WebSocket (публичный, без ключа) ──────────────────────

    async def _run_ws(self) -> None:
        delay = 5.0
        while not self._stopping:
            try:
                await self._connect_ws()
                delay = 5.0
            except Exception as e:
                log.warning(f"PF WS error: {e}")
            if not self._stopping:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def _connect_ws(self) -> None:
        if not self._market_ids:
            await asyncio.sleep(10)
            return

        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(
                PF_WS, heartbeat=30, max_msg_size=10 * 1024 * 1024
            ) as ws:
                log.info(f"PF WS connected, subscribing to {len(self._market_ids)} markets")

                # Подписываемся батчами по 50
                for i in range(0, len(self._market_ids), 50):
                    batch = self._market_ids[i:i + 50]
                    topics = [f"predictOrderbook/{mid}" for mid in batch]
                    await ws.send_str(json.dumps({
                        "method": "subscribe",
                        "requestId": _next_req_id(),
                        "params": topics,
                    }))
                    await asyncio.sleep(0.1)

                hb_task = asyncio.create_task(self._ws_heartbeat(ws))
                try:
                    async for msg in ws:
                        if self._stopping:
                            break
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await self._handle_ws_msg(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            log.warning(f"PF WS closed: {msg.type}")
                            break
                finally:
                    hb_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await hb_task

    async def _ws_heartbeat(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Отвечаем на heartbeat сервера по формату docs."""
        while not self._stopping:
            await asyncio.sleep(_WS_HEARTBEAT)
            try:
                await ws.send_str(json.dumps({
                    "method": "heartbeat",
                    "data": {"timestamp": int(time.time() * 1000)},
                }))
            except Exception:
                return

    async def _handle_ws_msg(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except Exception:
            return

        # Heartbeat от сервера — отвечаем timestamp
        if data.get("topic") == "heartbeat":
            return

        # Ответ на subscribe (type=R) — логируем ошибки
        if data.get("type") == "R":
            if not data.get("success"):
                log.debug(f"PF WS subscribe error: {data.get('error')}")
            return

        # Снапшот или обновление ордербука: topic = "predictOrderbook/{id}"
        topic = data.get("topic", "")
        if not topic.startswith("predictOrderbook/"):
            return

        market_id = str(data.get("data", {}).get("marketId", topic.split("/", 1)[1]))
        payload = data.get("data", {})

        bids = sorted(_levels_from_list(payload.get("bids", [])), key=lambda l: -l.price)
        asks = sorted(_levels_from_list(payload.get("asks", [])), key=lambda l: l.price)

        # Инкрементальное обновление
        msg_type = data.get("type", "snapshot")
        if msg_type == "update":
            book = await self._state.get_book("predictfun", market_id)
            if book:
                for lvl in bids:
                    book.bids = [l for l in book.bids if l.price != lvl.price]
                    if lvl.size > 0:
                        book.bids.append(lvl)
                book.bids.sort(key=lambda l: -l.price)
                for lvl in asks:
                    book.asks = [l for l in book.asks if l.price != lvl.price]
                    if lvl.size > 0:
                        book.asks.append(lvl)
                book.asks.sort(key=lambda l: l.price)
                book.ts = time.time()
                await self._state.update_book(book)
                return

        # Полный снапшот
        if bids or asks:
            book = OrderBook(
                market_id=market_id,
                platform="predictfun",
                bids=bids,
                asks=asks,
                ts=float(payload.get("updateTimestampMs", time.time() * 1000)) / 1000,
            )
            await self._state.update_book(book)

    # ── REST fallback (если WS не дал данных) ─────────────────

    async def _rest_poll_loop(self) -> None:
        """Добираем ордербуки через REST для рынков без WS данных."""
        # Ждём пока WS не поднимется
        await asyncio.sleep(30)
        while not self._stopping:
            # Только те рынки, у которых нет книги в state
            missing = []
            for mid in self._market_ids:
                book = await self._state.get_book("predictfun", mid)
                if book is None:
                    missing.append(mid)

            if missing:
                log.debug(f"PF REST fallback for {len(missing)} markets without WS book")
                for mid in missing[:20]:  # не больше 20 за цикл
                    if self._stopping:
                        break
                    await self._fetch_rest_book(mid)

            await asyncio.sleep(60)

    async def _fetch_rest_book(self, market_id: str) -> None:
        data = await self._get(f"{PF_API}/markets/{market_id}/orderbook")
        if not data:
            return
        ob = data.get("data", data)
        if not isinstance(ob, dict):
            return
        bids = sorted(_levels_from_list(ob.get("bids", [])), key=lambda l: -l.price)
        asks = sorted(_levels_from_list(ob.get("asks", [])), key=lambda l: l.price)
        if bids or asks:
            book = OrderBook(
                market_id=market_id,
                platform="predictfun",
                bids=bids,
                asks=asks,
                ts=float(ob.get("updateTimestampMs", time.time() * 1000)) / 1000,
            )
            await self._state.update_book(book)
