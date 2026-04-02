"""ClickHouse storage for arbitrage opportunities and statistics."""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Optional

from clickhouse_driver import Client

from arb_bot.config import Settings

log = logging.getLogger(__name__)

DDL = [
    # Arbitrage opportunities detected in each scan
    """
    CREATE TABLE IF NOT EXISTS arb_opportunities (
        ts           DateTime DEFAULT now(),
        scan_id      String,
        pf_market_id String,
        pm_token_id  String,
        pf_title     String,
        pm_title     String,
        match_score  Float32,
        direction    String,
        pf_yes_ask   Float32,
        pm_yes_ask   Float32,
        pm_yes_bid   Float32,
        eff_yes_cost Float32,
        eff_no_cost  Float32,
        arb_pct      Float32,
        arb_usd      Float32,
        pf_depth     Float32,
        pm_depth     Float32
    ) ENGINE = MergeTree()
    PARTITION BY toYYYYMM(ts)
    ORDER BY (ts, pf_market_id)
    TTL ts + INTERVAL 90 DAY
    """,

    # Simulated trades (orderbook-based, with all fees)
    """
    CREATE TABLE IF NOT EXISTS arb_simulations (
        ts               DateTime DEFAULT now(),
        session_id       String,
        pf_market_id     String,
        pm_token_id      String,
        pf_title         String,
        direction        String,
        yes_cost         Float32,
        no_cost          Float32,
        total_investment Float32,
        shares           Float32,
        expected_profit  Float32,
        profit_pct       Float32,
        budget_used      Float32,
        triggered_by     String    -- 'auto' | 'telegram' | 'api'
    ) ENGINE = MergeTree()
    PARTITION BY toYYYYMM(ts)
    ORDER BY (ts, session_id)
    TTL ts + INTERVAL 365 DAY
    """,

    # Matched market pairs (refreshed periodically)
    """
    CREATE TABLE IF NOT EXISTS arb_market_pairs (
        pf_market_id  String,
        pm_token_id   String,
        pf_title      String,
        pm_title      String,
        match_score   Float32,
        first_seen    DateTime DEFAULT now(),
        last_seen     DateTime DEFAULT now()
    ) ENGINE = ReplacingMergeTree(last_seen)
    ORDER BY (pf_market_id, pm_token_id)
    """,

    # Long-running simulation positions
    """
    CREATE TABLE IF NOT EXISTS arb_sim_positions (
        id               String,
        pf_market_id     String,
        pm_token_id      String,
        pf_title         String,
        direction        String,
        coin             String,
        yes_platform     String,
        entry_ts         DateTime,
        yes_entry_price  Float32,
        no_entry_price   Float32,
        entry_arb_pct    Float32,
        budget           Float32,
        yes_investment   Float32,
        no_investment    Float32,
        yes_shares       Float32,
        no_shares        Float32,
        status           String,
        exit_ts          Nullable(DateTime),
        exit_reason      String,
        yes_exit_price   Float32,
        no_exit_price    Float32,
        pnl_usd          Float32,
        pnl_pct          Float32
    ) ENGINE = ReplacingMergeTree()
    ORDER BY id
    TTL entry_ts + INTERVAL 365 DAY
    """,

    # Aggregated daily statistics
    """
    CREATE TABLE IF NOT EXISTS arb_daily_stats (
        date             Date DEFAULT today(),
        scans            UInt32 DEFAULT 0,
        opportunities    UInt32 DEFAULT 0,
        best_arb_pct     Float32 DEFAULT 0,
        avg_arb_pct      Float32 DEFAULT 0,
        simulated_trades UInt32 DEFAULT 0,
        simulated_profit Float32 DEFAULT 0,
        matched_pairs    UInt32 DEFAULT 0
    ) ENGINE = SummingMergeTree()
    PARTITION BY toYYYYMM(date)
    ORDER BY date
    TTL date + INTERVAL 365 DAY
    """,
]


class ArbDB:
    def __init__(self, cfg: Settings):
        self._cfg = cfg
        self._client: Optional[Client] = None

    def connect(self) -> None:
        self._client = Client(
            host=self._cfg.clickhouse_host,
            port=self._cfg.clickhouse_port,
            database=self._cfg.clickhouse_database,
        )
        log.info(f"ClickHouse connected: {self._cfg.clickhouse_host}:{self._cfg.clickhouse_port}")
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        for ddl in DDL:
            try:
                self._client.execute(ddl.strip())
            except Exception as e:
                log.error(f"DDL error: {e}\n{ddl[:80]}")

    def _exec(self, query: str, params: Any = None) -> Any:
        try:
            if params is not None:
                return self._client.execute(query, params)
            return self._client.execute(query)
        except Exception as e:
            log.error(f"ClickHouse query error: {e}")
            return None

    # ── Write ─────────────────────────────────────────────────

    def insert_opportunity(self, opp, scan_id: str) -> None:
        self._exec(
            """INSERT INTO arb_opportunities
               (scan_id, pf_market_id, pm_token_id, pf_title, pm_title,
                match_score, direction, pf_yes_ask, pm_yes_ask, pm_yes_bid,
                eff_yes_cost, eff_no_cost, arb_pct, arb_usd, pf_depth, pm_depth)
               VALUES""",
            [{
                "scan_id": scan_id,
                "pf_market_id": opp.pf_market_id,
                "pm_token_id": opp.pm_token_id,
                "pf_title": opp.pf_title,
                "pm_title": opp.pm_title,
                "match_score": opp.match_score,
                "direction": opp.direction,
                "pf_yes_ask": opp.pf_yes_ask,
                "pm_yes_ask": opp.pm_yes_ask,
                "pm_yes_bid": opp.pm_yes_bid,
                "eff_yes_cost": opp.eff_yes_cost,
                "eff_no_cost": opp.eff_no_cost,
                "arb_pct": opp.arb_pct,
                "arb_usd": opp.arb_usd_per_100,
                "pf_depth": opp.pf_ask_depth,
                "pm_depth": opp.pm_ask_depth,
            }],
        )

    def insert_simulation(self, opp, session_id: str, triggered_by: str = "auto") -> None:
        sim = opp.sim
        if not sim:
            return
        self._exec(
            """INSERT INTO arb_simulations
               (session_id, pf_market_id, pm_token_id, pf_title, direction,
                yes_cost, no_cost, total_investment, shares, expected_profit,
                profit_pct, budget_used, triggered_by)
               VALUES""",
            [{
                "session_id": session_id,
                "pf_market_id": opp.pf_market_id,
                "pm_token_id": opp.pm_token_id,
                "pf_title": opp.pf_title,
                "direction": opp.direction,
                "yes_cost": opp.eff_yes_cost,
                "no_cost": opp.eff_no_cost,
                "total_investment": sim.get("total_investment", 0),
                "shares": sim.get("shares", 0),
                "expected_profit": sim.get("expected_profit", 0),
                "profit_pct": sim.get("profit_pct", 0),
                "budget_used": sim.get("total_investment", 0),
                "triggered_by": triggered_by,
            }],
        )

    def upsert_sim_position(self, pos) -> None:
        from datetime import datetime
        self._exec(
            """INSERT INTO arb_sim_positions
               (id, pf_market_id, pm_token_id, pf_title, direction, coin,
                yes_platform, entry_ts, yes_entry_price, no_entry_price,
                entry_arb_pct, budget, yes_investment, no_investment,
                yes_shares, no_shares, status, exit_ts, exit_reason,
                yes_exit_price, no_exit_price, pnl_usd, pnl_pct)
               VALUES""",
            [{
                "id": pos.id,
                "pf_market_id": pos.pf_market_id,
                "pm_token_id": pos.pm_token_id,
                "pf_title": pos.pf_title,
                "direction": pos.direction,
                "coin": pos.coin,
                "yes_platform": pos.yes_platform,
                "entry_ts": datetime.utcfromtimestamp(pos.entry_ts),
                "yes_entry_price": pos.yes_entry_price,
                "no_entry_price": pos.no_entry_price,
                "entry_arb_pct": pos.entry_arb_pct,
                "budget": pos.budget,
                "yes_investment": pos.yes_investment,
                "no_investment": pos.no_investment,
                "yes_shares": pos.yes_shares,
                "no_shares": pos.no_shares,
                "status": pos.status,
                "exit_ts": datetime.utcfromtimestamp(pos.exit_ts) if pos.exit_ts else None,
                "exit_reason": pos.exit_reason or "",
                "yes_exit_price": pos.yes_exit_price,
                "no_exit_price": pos.no_exit_price,
                "pnl_usd": pos.pnl_usd,
                "pnl_pct": pos.pnl_pct,
            }],
        )

    def truncate_sim_data(self) -> None:
        """Truncate all simulation and opportunity tables (fresh start)."""
        for table in ("arb_sim_positions", "arb_opportunities", "arb_simulations", "arb_daily_stats"):
            self._exec(f"TRUNCATE TABLE IF EXISTS {table}")
        log.info("Truncated sim/opportunity tables")

    def get_recent_sim_positions(self, limit: int = 20, status: str = "") -> list[dict]:
        where = f"WHERE status = '{status}'" if status else ""
        rows = self._exec(
            f"""SELECT id, pf_title, direction, coin, yes_platform,
                       entry_ts, yes_entry_price, no_entry_price, entry_arb_pct,
                       budget, status, exit_ts, exit_reason, pnl_usd, pnl_pct
                FROM arb_sim_positions FINAL
                {where}
                ORDER BY entry_ts DESC
                LIMIT {limit}"""
        )
        if not rows:
            return []
        cols = ["id", "pf_title", "direction", "coin", "yes_platform",
                "entry_ts", "yes_entry_price", "no_entry_price", "entry_arb_pct",
                "budget", "status", "exit_ts", "exit_reason", "pnl_usd", "pnl_pct"]
        return [dict(zip(cols, row)) for row in rows]

    def upsert_market_pair(self, pf_id: str, pm_token: str,
                           pf_title: str, pm_title: str, score: float) -> None:
        self._exec(
            """INSERT INTO arb_market_pairs
               (pf_market_id, pm_token_id, pf_title, pm_title, match_score, last_seen)
               VALUES""",
            [{
                "pf_market_id": pf_id,
                "pm_token_id": pm_token,
                "pf_title": pf_title,
                "pm_title": pm_title,
                "match_score": score,
                "last_seen": datetime.utcnow(),
            }],
        )

    def update_daily_stats(self, n_opps: int, best_pct: float, avg_pct: float,
                           n_pairs: int) -> None:
        self._exec(
            """INSERT INTO arb_daily_stats
               (scans, opportunities, best_arb_pct, avg_arb_pct, matched_pairs)
               VALUES""",
            [{
                "scans": 1,
                "opportunities": n_opps,
                "best_arb_pct": best_pct,
                "avg_arb_pct": avg_pct,
                "matched_pairs": n_pairs,
            }],
        )

    # ── Read ──────────────────────────────────────────────────

    def get_recent_opportunities(self, limit: int = 20) -> list[dict]:
        rows = self._exec(
            f"""SELECT ts, direction, pf_title, pm_title,
                       pf_yes_ask, pm_yes_ask, arb_pct, arb_usd, match_score
                FROM arb_opportunities
                ORDER BY ts DESC
                LIMIT {limit}"""
        )
        if not rows:
            return []
        cols = ["ts", "direction", "pf_title", "pm_title",
                "pf_yes_ask", "pm_yes_ask", "arb_pct", "arb_usd", "match_score"]
        return [dict(zip(cols, row)) for row in rows]

    def get_best_arb(self) -> Optional[dict]:
        rows = self._exec(
            """SELECT ts, direction, pf_title, pm_title,
                      pf_yes_ask, pm_yes_ask, arb_pct, arb_usd, match_score
               FROM arb_opportunities
               WHERE ts >= now() - INTERVAL 1 HOUR
               ORDER BY arb_pct DESC
               LIMIT 1"""
        )
        if not rows:
            return None
        cols = ["ts", "direction", "pf_title", "pm_title",
                "pf_yes_ask", "pm_yes_ask", "arb_pct", "arb_usd", "match_score"]
        return dict(zip(cols, rows[0]))

    def get_stats_summary(self) -> dict:
        rows = self._exec(
            """SELECT
                 countIf(ts >= now() - INTERVAL 1 HOUR)    AS last_1h,
                 countIf(ts >= now() - INTERVAL 24 HOUR)   AS last_24h,
                 maxIf(arb_pct, ts >= now() - INTERVAL 24 HOUR) AS best_24h,
                 ifNull(avgIf(arb_pct, ts >= now() - INTERVAL 24 HOUR AND arb_pct > 0), 0) AS avg_24h,
                 count()                                    AS total
               FROM arb_opportunities"""
        )
        if not rows or not rows[0]:
            return {"last_1h": 0, "last_24h": 0, "best_24h": 0.0, "avg_24h": 0.0, "total": 0}
        r = rows[0]
        return {
            "last_1h": r[0],
            "last_24h": r[1],
            "best_24h": round(float(r[2] or 0), 3),
            "avg_24h": round(float(r[3] or 0), 3),
            "total": r[4],
        }

    def get_simulation_stats(self) -> dict:
        rows = self._exec(
            """SELECT
                 count()                                       AS total_sims,
                 sum(expected_profit)                          AS total_profit,
                 sum(total_investment)                         AS total_invested,
                 ifNull(avg(profit_pct), 0)                    AS avg_profit_pct,
                 maxIf(profit_pct, ts >= now() - INTERVAL 24 HOUR) AS best_24h_pct
               FROM arb_simulations"""
        )
        if not rows or not rows[0]:
            return {}
        r = rows[0]
        return {
            "total_sims": r[0],
            "total_profit": round(float(r[1] or 0), 2),
            "total_invested": round(float(r[2] or 0), 2),
            "avg_profit_pct": round(float(r[3] or 0), 3),
            "best_24h_pct": round(float(r[4] or 0), 3),
        }

    def get_recent_simulations(self, limit: int = 10) -> list[dict]:
        rows = self._exec(
            f"""SELECT ts, direction, pf_title, yes_cost, no_cost,
                       total_investment, expected_profit, profit_pct, triggered_by
                FROM arb_simulations
                ORDER BY ts DESC
                LIMIT {limit}"""
        )
        if not rows:
            return []
        cols = ["ts", "direction", "pf_title", "yes_cost", "no_cost",
                "total_investment", "expected_profit", "profit_pct", "triggered_by"]
        return [dict(zip(cols, row)) for row in rows]

    def get_matched_pairs(self, limit: int = 50) -> list[dict]:
        rows = self._exec(
            f"""SELECT pf_market_id, pm_token_id, pf_title, pm_title, match_score,
                       first_seen, last_seen
                FROM arb_market_pairs FINAL
                ORDER BY match_score DESC
                LIMIT {limit}"""
        )
        if not rows:
            return []
        cols = ["pf_market_id", "pm_token_id", "pf_title", "pm_title",
                "match_score", "first_seen", "last_seen"]
        return [dict(zip(cols, row)) for row in rows]
