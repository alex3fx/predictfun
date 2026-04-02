"""Central engine: orchestrates feeds, matching, detection, storage."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Optional

from arb_bot.arb.detector import ArbOpportunity, scan_all_pairs
from arb_bot.arb.matcher import MarketPair, match_markets
from arb_bot.arb.simulation import SimEngine
from arb_bot.config import Settings, get_settings
from arb_bot.db.clickhouse import ArbDB
from arb_bot.feeds.polymarket import PolymarketFeed
from arb_bot.feeds.predictfun import PredictFunFeed
from arb_bot.feeds.state import SharedState

log = logging.getLogger(__name__)

SCAN_INTERVAL = 30.0       # seconds between scans
REMATCH_INTERVAL = 600.0   # seconds between market re-matching


class ArbEngine:
    def __init__(self, cfg: Optional[Settings] = None):
        self.cfg = cfg or get_settings()
        self.state = SharedState()
        self.start_time = time.time()
        self.scan_count = 0
        self.last_scan_ts: Optional[str] = None

        # Matched market pairs
        self.pairs: list[MarketPair] = []
        self._last_match_time = 0.0

        # Latest scan results
        self.last_opportunities: list[ArbOpportunity] = []

        # Components
        self._pf_feed = PredictFunFeed(self.state, self.cfg)
        self._pm_feed = PolymarketFeed(self.state, self.cfg)
        self.db: Optional[ArbDB] = None
        self.sim: Optional[SimEngine] = None

        self._scan_task: Optional[asyncio.Task] = None
        self._stopping = False

    @property
    def n_pairs(self) -> int:
        return len(self.pairs)

    # ── Lifecycle ─────────────────────────────────────────────

    async def start(self) -> None:
        # Connect DB
        try:
            self.db = ArbDB(self.cfg)
            self.db.connect()
        except Exception as e:
            log.error(f"ClickHouse unavailable: {e}")
            self.db = None

        # Init simulation engine
        self.sim = SimEngine(self.state, self.cfg, self.db)

        # Start feeds
        await self._pf_feed.start()
        await self._pm_feed.start()

        # Give feeds a moment to load markets before first scan
        await asyncio.sleep(5)

        # Start scan loop
        self._scan_task = asyncio.create_task(self._scan_loop())
        log.info("ArbEngine started")

    async def stop(self) -> None:
        self._stopping = True
        if self._scan_task:
            self._scan_task.cancel()
        await self._pf_feed.stop()
        await self._pm_feed.stop()
        log.info("ArbEngine stopped")

    # ── Scan loop ─────────────────────────────────────────────

    async def _scan_loop(self) -> None:
        while not self._stopping:
            try:
                await self.scan_now()
            except Exception as e:
                log.error(f"Scan error: {e}")
            await asyncio.sleep(SCAN_INTERVAL)

    async def scan_now(self, force_rematch: bool = False) -> list[ArbOpportunity]:
        """
        Run one full scan: re-match if needed, detect arb, store results.
        Returns ALL detected opportunities (not filtered by min_arb_pct).
        """
        # Re-match markets periodically
        if force_rematch or (time.time() - self._last_match_time > REMATCH_INTERVAL):
            await self._rematch()

        if not self.pairs:
            log.debug("No pairs to scan")
            return []

        all_opps = await scan_all_pairs(self.pairs, self.state, self.cfg)
        self.scan_count += 1
        self.last_scan_ts = time.strftime("%H:%M:%S")

        # Store all opportunities above 0% in ClickHouse
        scan_id = str(uuid.uuid4())[:8]
        if self.db:
            positive_opps = [o for o in all_opps if o.arb_pct > 0]
            for opp in positive_opps:
                self.db.insert_opportunity(opp, scan_id)
            n_pos = len(positive_opps)
            if n_pos:
                best = max(o.arb_pct for o in positive_opps)
                avg = sum(o.arb_pct for o in positive_opps) / n_pos
                self.db.update_daily_stats(n_pos, best, avg, len(self.pairs))

        # Update last_opportunities with filtered list
        self.last_opportunities = [o for o in all_opps if o.arb_pct >= self.cfg.min_arb_pct]

        # Long-running simulation: open new positions and check exits
        if self.sim:
            for opp in self.last_opportunities:
                await self.sim.try_open(opp)
            closed = await self.sim.check_exits()
            if closed:
                log.info(f"SIM: {len(closed)} positions closed this scan")

        if all_opps:
            best = all_opps[0]
            log.info(
                f"Scan #{self.scan_count}: {len(all_opps)} opps "
                f"(best: {best.arb_pct:+.3f}%, >{self.cfg.min_arb_pct}%: {len(self.last_opportunities)})"
            )
        else:
            log.info(f"Scan #{self.scan_count}: no opportunities (pairs: {len(self.pairs)})")

        return all_opps

    async def _rematch(self) -> None:
        pf_markets = await self.state.get_markets("predictfun")
        pm_markets = await self.state.get_markets("polymarket")

        if not pf_markets:
            log.warning("No predict.fun markets for matching")
            return
        if not pm_markets:
            log.warning("No Polymarket markets for matching")
            return

        self.pairs = match_markets(pf_markets, pm_markets, self.cfg.min_match_score)
        self._last_match_time = time.time()
        log.info(f"Re-matched: {len(pf_markets)} PF × {len(pm_markets)} PM → {len(self.pairs)} pairs")

        # Also refresh polymarket REST books for matched tokens
        pm_tokens = [p.pm_yes_token for p in self.pairs if p.pm_yes_token]
        if pm_tokens:
            await self._pm_feed.fetch_books_rest(pm_tokens[:50])

        # Upsert pairs into ClickHouse
        if self.db:
            for p in self.pairs:
                self.db.upsert_market_pair(
                    p.pf_market.id, p.pm_yes_token,
                    p.pf_market.title, p.pm_market.title,
                    p.match_score,
                )
