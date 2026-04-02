"""FastAPI routes — mirrors Telegram bot commands for testability."""
from __future__ import annotations

import time
import uuid
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

app = FastAPI(title="Arb Bot API", version="1.0.0")

# These are injected by main.py after startup
_engine = None  # ArbEngine instance


def init_app(engine) -> None:
    global _engine
    _engine = engine


def _require_engine():
    if _engine is None:
        raise HTTPException(503, "Engine not initialized")
    return _engine


# ── Status ────────────────────────────────────────────────────────────────────

@app.get("/status")
async def status():
    """Current system status (mirrors /status bot command)."""
    eng = _require_engine()
    snap = await eng.state.snapshot()
    return {
        "ok": True,
        "uptime_sec": round(time.time() - eng.start_time),
        "state": snap,
        "pairs": eng.n_pairs,
        "scan_count": eng.scan_count,
        "last_scan": eng.last_scan_ts,
    }


# ── Arbitrage ─────────────────────────────────────────────────────────────────

@app.get("/arb")
async def get_arb(limit: int = Query(10, ge=1, le=50)):
    """
    Current arbitrage opportunities (mirrors /arb bot command).
    Returns top opportunities sorted by profit %.
    """
    eng = _require_engine()
    opps = eng.last_opportunities[:limit]

    if not opps:
        # Check why there are no opportunities
        snap = await eng.state.snapshot()
        reason = _explain_no_arb(snap, eng.n_pairs)
        return {
            "opportunities": [],
            "count": 0,
            "no_arb_reason": reason,
        }

    return {
        "opportunities": [_opp_to_dict(o) for o in opps],
        "count": len(opps),
        "min_arb_pct": eng.cfg.min_arb_pct,
    }


def _explain_no_arb(snap: dict, n_pairs: int) -> str:
    if snap["pf_markets"] == 0:
        return "No predict.fun markets loaded (check API key or connectivity)"
    if snap["pm_markets"] == 0:
        return "No Polymarket markets loaded"
    if n_pairs == 0:
        return "No matching markets found between predict.fun and Polymarket"
    if snap["pf_books"] == 0:
        return "No predict.fun orderbooks yet (waiting for polling cycle)"
    if snap["pm_books"] == 0:
        return "No Polymarket orderbooks yet (waiting for WebSocket)"
    return "No arbitrage opportunities exceed the minimum threshold"


@app.get("/arb/all")
async def get_all_arb():
    """All opportunities including sub-threshold ones."""
    eng = _require_engine()
    all_opps = await eng.scan_now()
    return {
        "opportunities": [_opp_to_dict(o) for o in all_opps],
        "count": len(all_opps),
    }


def _opp_to_dict(opp) -> dict:
    return {
        "pf_market_id": opp.pf_market_id,
        "pm_token_id": opp.pm_token_id,
        "pf_title": opp.pf_title,
        "pm_title": opp.pm_title,
        "match_score": round(opp.match_score, 1),
        "direction": opp.direction,
        "pf_yes_ask": round(opp.pf_yes_ask, 4),
        "pm_yes_ask": round(opp.pm_yes_ask, 4),
        "pm_yes_bid": round(opp.pm_yes_bid, 4),
        "eff_yes_cost": round(opp.eff_yes_cost, 4),
        "eff_no_cost": round(opp.eff_no_cost, 4),
        "arb_pct": round(opp.arb_pct, 4),
        "arb_usd_per_100": round(opp.arb_usd_per_100, 4),
        "pf_depth_usd": round(opp.pf_ask_depth, 2),
        "pm_depth_usd": round(opp.pm_ask_depth, 2),
        "ts": opp.ts,
    }


# ── Simulate ──────────────────────────────────────────────────────────────────

class SimulateRequest(BaseModel):
    pf_market_id: Optional[str] = None   # None = use top opportunity
    budget: Optional[float] = None        # None = use config default


@app.post("/simulate")
async def simulate(req: SimulateRequest = SimulateRequest()):
    """
    Simulate buying the top arbitrage opportunity (mirrors /simulate).
    Executes orderbook walk with all fees.
    """
    eng = _require_engine()
    budget = req.budget or eng.cfg.budget_per_bet
    session_id = str(uuid.uuid4())[:8]

    opps = eng.last_opportunities
    if req.pf_market_id:
        opps = [o for o in opps if o.pf_market_id == req.pf_market_id]

    if not opps:
        return {"simulated": False, "reason": "No qualifying opportunities"}

    opp = opps[0]
    from arb_bot.arb.fees import simulate_trade
    sim = simulate_trade(opp.eff_yes_cost, opp.eff_no_cost, budget)

    if not sim:
        return {"simulated": False, "reason": "Cannot compute trade"}

    # Store in ClickHouse
    import dataclasses
    opp_copy = dataclasses.replace(opp, sim=sim)
    if eng.db:
        eng.db.insert_simulation(opp_copy, session_id, triggered_by="api")

    return {
        "simulated": True,
        "session_id": session_id,
        "market": opp.pf_title,
        "direction": opp.direction,
        "arb_pct": round(opp.arb_pct, 4),
        "trade": {
            "yes_cost_per_share": round(opp.eff_yes_cost, 4),
            "no_cost_per_share": round(opp.eff_no_cost, 4),
            "shares": round(sim["shares"], 2),
            "yes_investment_usd": round(sim["yes_investment"], 2),
            "no_investment_usd": round(sim["no_investment"], 2),
            "total_investment_usd": round(sim["total_investment"], 2),
            "expected_profit_usd": round(sim["expected_profit"], 4),
            "profit_pct": round(sim["profit_pct"], 4),
        },
    }


# ── Statistics ────────────────────────────────────────────────────────────────

@app.get("/stats")
async def stats():
    """Arbitrage statistics from ClickHouse (mirrors /stats)."""
    eng = _require_engine()
    if eng.db is None:
        raise HTTPException(503, "Database not connected")
    s = eng.db.get_stats_summary()
    sim = eng.db.get_simulation_stats()
    return {"opportunities": s, "simulations": sim}


@app.get("/stats/recent")
async def recent_stats(limit: int = Query(20, ge=1, le=100)):
    """Recent arbitrage opportunities from history."""
    eng = _require_engine()
    if eng.db is None:
        raise HTTPException(503, "Database not connected")
    rows = eng.db.get_recent_opportunities(limit)
    return {"rows": rows, "count": len(rows)}


@app.get("/stats/simulations")
async def sim_stats(limit: int = Query(10, ge=1, le=100)):
    """Recent simulated trades."""
    eng = _require_engine()
    if eng.db is None:
        raise HTTPException(503, "Database not connected")
    rows = eng.db.get_recent_simulations(limit)
    return {"rows": rows, "count": len(rows)}


# ── Budget ────────────────────────────────────────────────────────────────────

@app.get("/budget")
async def budget():
    """Current budget configuration and simulation P&L (mirrors /budget)."""
    eng = _require_engine()
    sim_stats = eng.db.get_simulation_stats() if eng.db else {}
    return {
        "budget_per_bet": eng.cfg.budget_per_bet,
        "total_budget": eng.cfg.total_budget,
        "simulated_invested": sim_stats.get("total_invested", 0),
        "simulated_profit": sim_stats.get("total_profit", 0),
        "simulated_trades": sim_stats.get("total_sims", 0),
    }


# ── Markets ───────────────────────────────────────────────────────────────────

@app.get("/markets")
async def markets(limit: int = Query(20, ge=1, le=100)):
    """Matched market pairs (mirrors /markets)."""
    eng = _require_engine()
    if eng.db is None:
        pairs = [
            {
                "pf_title": p.pf_market.title,
                "pm_title": p.pm_market.title,
                "match_score": round(p.match_score, 1),
                "pf_market_id": p.pf_market.id,
                "pm_token_id": p.pm_yes_token,
            }
            for p in eng.pairs[:limit]
        ]
    else:
        pairs = eng.db.get_matched_pairs(limit)
    return {"pairs": pairs, "count": len(pairs)}


@app.get("/markets/raw")
async def markets_raw():
    """Raw market counts from both platforms."""
    eng = _require_engine()
    pf = await eng.state.get_markets("predictfun")
    pm = await eng.state.get_markets("polymarket")
    return {
        "predictfun": len(pf),
        "polymarket": len(pm),
        "pairs": eng.n_pairs,
    }


# ── Fees ──────────────────────────────────────────────────────────────────────

@app.get("/fees")
async def fees():
    """Current fee parameters for both platforms (mirrors /fees)."""
    eng = _require_engine()
    cfg = eng.cfg
    from arb_bot.arb.fees import polymarket_fee_per_share
    # Show fee at common price points
    price_points = [0.10, 0.25, 0.50, 0.75, 0.90]
    pm_fees = {
        f"p={p}": round(polymarket_fee_per_share(p, cfg) * 100, 4)
        for p in price_points
    }
    return {
        "polymarket": {
            "model": "per_trade",
            "formula": "fee = 0.25 * (p*(1-p))^2",
            "fee_rate": cfg.polymarket_fee_rate,
            "fee_exponent": cfg.polymarket_fee_exponent,
            "fee_pct_by_price": pm_fees,
            "note": "Only for crypto markets (BTC/ETH/SOL/XRP)",
        },
        "predictfun": {
            "model": "settlement_taker",
            "fee_rate": cfg.predictfun_fee_rate,
            "fee_pct": cfg.predictfun_fee_rate * 100,
            "effective_payout": round(1 - cfg.predictfun_fee_rate, 4),
            "note": "Fee charged on winning side at market resolution",
        },
    }


# ── Config ────────────────────────────────────────────────────────────────────

class ConfigUpdate(BaseModel):
    min_arb_pct: Optional[float] = None
    budget_per_bet: Optional[float] = None
    total_budget: Optional[float] = None
    predictfun_fee_rate: Optional[float] = None
    min_match_score: Optional[float] = None


@app.patch("/config")
async def update_config(req: ConfigUpdate):
    """Update runtime configuration (mirrors /set_* bot commands)."""
    eng = _require_engine()
    changes = {}
    if req.min_arb_pct is not None:
        eng.cfg.min_arb_pct = req.min_arb_pct
        changes["min_arb_pct"] = req.min_arb_pct
    if req.budget_per_bet is not None:
        eng.cfg.budget_per_bet = req.budget_per_bet
        changes["budget_per_bet"] = req.budget_per_bet
    if req.total_budget is not None:
        eng.cfg.total_budget = req.total_budget
        changes["total_budget"] = req.total_budget
    if req.predictfun_fee_rate is not None:
        eng.cfg.predictfun_fee_rate = req.predictfun_fee_rate
        changes["predictfun_fee_rate"] = req.predictfun_fee_rate
    if req.min_match_score is not None:
        eng.cfg.min_match_score = req.min_match_score
        changes["min_match_score"] = req.min_match_score
    return {"updated": changes}


@app.get("/config")
async def get_config():
    """Current configuration."""
    eng = _require_engine()
    return {
        "min_arb_pct": eng.cfg.min_arb_pct,
        "budget_per_bet": eng.cfg.budget_per_bet,
        "total_budget": eng.cfg.total_budget,
        "predictfun_fee_rate": eng.cfg.predictfun_fee_rate,
        "polymarket_fee_rate": eng.cfg.polymarket_fee_rate,
        "min_match_score": eng.cfg.min_match_score,
    }


# ── Long-running Simulation ───────────────────────────────────────────────────

@app.get("/sim/summary")
async def sim_summary():
    """Summary of the long-running simulation (open/closed positions, P&L)."""
    eng = _require_engine()
    if eng.sim is None:
        raise HTTPException(503, "Simulation engine not initialized")
    return eng.sim.summary()


@app.get("/sim/positions")
async def sim_positions(status: str = "", limit: int = Query(20, ge=1, le=100)):
    """Open or closed simulation positions. status: 'open' | 'closed' | '' (all)."""
    eng = _require_engine()
    if eng.sim is None:
        raise HTTPException(503, "Simulation engine not initialized")
    if status == "open":
        return {"positions": eng.sim.get_open_positions(), "count": len(eng.sim.open_positions)}
    if status == "closed":
        return {"positions": eng.sim.get_closed_positions(limit), "count": len(eng.sim.closed_positions)}
    all_pos = eng.sim.get_open_positions() + eng.sim.get_closed_positions(limit)
    return {"positions": all_pos, "count": len(all_pos)}


@app.post("/sim/open")
async def sim_open_now():
    """Force-open simulation positions for all current qualifying opportunities."""
    eng = _require_engine()
    if eng.sim is None:
        raise HTTPException(503, "Simulation engine not initialized")
    opened = []
    for opp in eng.last_opportunities:
        pos = await eng.sim.try_open(opp)
        if pos:
            opened.append(pos.to_dict())
    return {"opened": len(opened), "positions": opened}


@app.post("/sim/close/{position_id}")
async def sim_close(position_id: str):
    """Manually close a simulation position."""
    eng = _require_engine()
    if eng.sim is None:
        raise HTTPException(503, "Simulation engine not initialized")
    from arb_bot.arb.simulation import ExitReason
    pos = eng.sim._positions.get(position_id)
    if pos is None:
        raise HTTPException(404, f"Position {position_id} not found")
    if pos.status != "open":
        return {"closed": False, "reason": "Already closed"}
    closed = eng.sim._close_position(pos, pos.yes_entry_price, pos.no_entry_price,
                                      ExitReason.MANUAL, 0.0, 0.0)
    return {"closed": True, "position": closed.to_dict()}


# ── Refresh ───────────────────────────────────────────────────────────────────

@app.post("/refresh")
async def refresh():
    """Force immediate re-scan and market re-matching (mirrors /refresh)."""
    eng = _require_engine()
    opps = await eng.scan_now(force_rematch=True)
    return {
        "scanned": True,
        "pairs": eng.n_pairs,
        "opportunities": len(opps),
        "best_arb_pct": round(opps[0].arb_pct, 4) if opps else None,
    }
