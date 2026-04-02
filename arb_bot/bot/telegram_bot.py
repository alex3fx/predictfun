"""Telegram bot for arbitrage monitoring."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import uuid
from typing import TYPE_CHECKING

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from arb_bot.arb.fees import simulate_trade

if TYPE_CHECKING:
    from arb_bot.engine import ArbEngine

log = logging.getLogger(__name__)

MAX_MSG = 4000


def _chunk(text: str, size: int = MAX_MSG) -> list[str]:
    parts = []
    while text:
        parts.append(text[:size])
        text = text[size:]
    return parts


async def _send_chunks(msg: Message, text: str) -> None:
    for part in _chunk(text):
        await msg.answer(part, parse_mode="HTML")


class ArbTelegramBot:
    def __init__(self, engine: "ArbEngine"):
        self._engine = engine
        self._bot = Bot(token=engine.cfg.telegram_bot_token)
        self._dp = Dispatcher()
        self._register_handlers()

    def _allowed(self, msg: Message) -> bool:
        allowed = self._engine.cfg.telegram_allowed_users
        return not allowed or msg.from_user.id in allowed

    def _register_handlers(self) -> None:
        dp = self._dp
        eng = self._engine

        @dp.message(Command("start"))
        async def cmd_start(msg: Message):
            if not self._allowed(msg):
                return
            snap = await eng.state.snapshot()
            text = (
                "<b>Arbitrage Monitor</b>\n\n"
                f"Platforms: <b>predict.fun</b> ↔ <b>Polymarket</b>\n"
                f"PF markets: {snap['pf_markets']} | books: {snap['pf_books']}\n"
                f"PM markets: {snap['pm_markets']} | books: {snap['pm_books']}\n"
                f"Matched pairs: <b>{eng.n_pairs}</b>\n"
                f"Min arb threshold: <b>{eng.cfg.min_arb_pct}%</b>\n"
                f"Budget: <b>${eng.cfg.budget_per_bet}</b> per bet\n\n"
                "Commands:\n"
                "/arb — current opportunities\n"
                "/stats — statistics\n"
                "/simulate — simulate top trade\n"
                "/budget — budget & P&L\n"
                "/markets — matched pairs\n"
                "/fees — fee structure\n"
                "/status — system status\n"
                "/refresh — force rescan\n"
                "/set_min_arb &lt;pct&gt; — set threshold\n"
                "/sim_status — simulation P&amp;L\n"
                "/sim_positions [open|closed] — positions\n"
            )
            await msg.answer(text, parse_mode="HTML")

        @dp.message(Command("status"))
        async def cmd_status(msg: Message):
            if not self._allowed(msg):
                return
            import time
            snap = await eng.state.snapshot()
            uptime = round(time.time() - eng.start_time)
            text = (
                "<b>System Status</b>\n\n"
                f"Uptime: {uptime}s\n"
                f"Scans: {eng.scan_count}\n"
                f"Last scan: {eng.last_scan_ts or 'never'}\n\n"
                f"predict.fun: {snap['pf_markets']} markets, {snap['pf_books']} orderbooks\n"
                f"Polymarket: {snap['pm_markets']} markets, {snap['pm_books']} orderbooks\n"
                f"Matched pairs: {eng.n_pairs}\n"
                f"Pending opps: {len(eng.last_opportunities)}"
            )
            await msg.answer(text, parse_mode="HTML")

        @dp.message(Command("arb"))
        async def cmd_arb(msg: Message):
            if not self._allowed(msg):
                return
            # Parse optional limit from command args
            args = msg.text.split()
            limit = int(args[1]) if len(args) > 1 and args[1].isdigit() else 5

            opps = eng.last_opportunities[:limit]

            if not opps:
                snap = await eng.state.snapshot()
                reason = _explain_no_arb(snap, eng.n_pairs, eng.cfg.min_arb_pct)
                await msg.answer(f"<b>No arbitrage opportunities</b>\n\n{reason}", parse_mode="HTML")
                return

            lines = [f"<b>Top {len(opps)} Arbitrage Opportunities</b>\n"]
            for i, o in enumerate(opps, 1):
                dir_emoji = "🟢" if o.arb_pct > 0 else "🔴"
                lines.append(
                    f"{dir_emoji} <b>#{i}</b> {o.pf_title[:50]}\n"
                    f"  Direction: {o.direction}\n"
                    f"  Arb: <b>{o.arb_pct:+.3f}%</b> | ${o.arb_usd_per_100:.3f} per $100\n"
                    f"  PF ask: {o.pf_yes_ask:.4f} | PM ask: {o.pm_yes_ask:.4f}\n"
                    f"  Eff costs: {o.eff_yes_cost:.4f} + {o.eff_no_cost:.4f}\n"
                    f"  Match score: {o.match_score:.0f}/100\n"
                )
            await _send_chunks(msg, "\n".join(lines))

        @dp.message(Command("simulate"))
        async def cmd_simulate(msg: Message):
            if not self._allowed(msg):
                return
            args = msg.text.split()
            budget = float(args[1]) if len(args) > 1 else eng.cfg.budget_per_bet

            opps = eng.last_opportunities
            if not opps:
                await msg.answer("No opportunities to simulate. Try /refresh first.")
                return

            opp = opps[0]
            sim = simulate_trade(opp.eff_yes_cost, opp.eff_no_cost, budget)
            session_id = str(uuid.uuid4())[:8]

            if eng.db:
                import dataclasses
                opp_copy = dataclasses.replace(opp, sim=sim)
                eng.db.insert_simulation(opp_copy, session_id, triggered_by="telegram")

            if not sim:
                await msg.answer("Cannot compute simulation for this opportunity.")
                return

            text = (
                f"<b>Simulation #{session_id}</b>\n\n"
                f"Market: {opp.pf_title[:60]}\n"
                f"Direction: {opp.direction}\n"
                f"Arb: <b>{opp.arb_pct:+.4f}%</b>\n\n"
                f"<b>Trade details (${budget:.0f} budget):</b>\n"
                f"YES cost/share: {opp.eff_yes_cost:.4f}\n"
                f"NO cost/share: {opp.eff_no_cost:.4f}\n"
                f"Shares to buy: {sim['shares']:.2f}\n"
                f"YES investment: ${sim['yes_investment']:.2f}\n"
                f"NO investment: ${sim['no_investment']:.2f}\n"
                f"Total invested: ${sim['total_investment']:.2f}\n"
                f"Expected profit: <b>${sim['expected_profit']:.4f}</b>\n"
                f"Profit %: <b>{sim['profit_pct']:.4f}%</b>\n\n"
                f"PF depth: ${opp.pf_ask_depth:.0f} | PM depth: ${opp.pm_ask_depth:.0f}"
            )
            await msg.answer(text, parse_mode="HTML")

        @dp.message(Command("stats"))
        async def cmd_stats(msg: Message):
            if not self._allowed(msg):
                return
            if eng.db is None:
                await msg.answer("Database not available.")
                return
            s = eng.db.get_stats_summary()
            sim = eng.db.get_simulation_stats()
            text = (
                "<b>Arbitrage Statistics</b>\n\n"
                f"Opportunities last 1h: {s.get('last_1h', 0)}\n"
                f"Opportunities last 24h: {s.get('last_24h', 0)}\n"
                f"Best arb 24h: {s.get('best_24h', 0):.3f}%\n"
                f"Avg arb 24h: {s.get('avg_24h', 0):.3f}%\n"
                f"Total recorded: {s.get('total', 0)}\n\n"
                f"<b>Simulations</b>\n"
                f"Total: {sim.get('total_sims', 0)}\n"
                f"Total invested: ${sim.get('total_invested', 0):.2f}\n"
                f"Total profit: ${sim.get('total_profit', 0):.4f}\n"
                f"Avg profit: {sim.get('avg_profit_pct', 0):.3f}%\n"
            )
            await msg.answer(text, parse_mode="HTML")

        @dp.message(Command("budget"))
        async def cmd_budget(msg: Message):
            if not self._allowed(msg):
                return
            sim_stats = eng.db.get_simulation_stats() if eng.db else {}
            text = (
                "<b>Budget & P&amp;L</b>\n\n"
                f"Budget per bet: ${eng.cfg.budget_per_bet:.2f}\n"
                f"Total budget: ${eng.cfg.total_budget:.2f}\n\n"
                f"Simulated invested: ${sim_stats.get('total_invested', 0):.2f}\n"
                f"Simulated profit: ${sim_stats.get('total_profit', 0):.4f}\n"
                f"Simulated trades: {sim_stats.get('total_sims', 0)}\n"
            )
            await msg.answer(text, parse_mode="HTML")

        @dp.message(Command("markets"))
        async def cmd_markets(msg: Message):
            if not self._allowed(msg):
                return
            args = msg.text.split()
            limit = int(args[1]) if len(args) > 1 and args[1].isdigit() else 10

            if eng.db:
                pairs = eng.db.get_matched_pairs(limit)
                lines = [f"<b>Matched Market Pairs ({len(pairs)})</b>\n"]
                for p in pairs:
                    lines.append(
                        f"Score: {p.get('match_score', 0):.0f}\n"
                        f"PF: {str(p.get('pf_title', ''))[:50]}\n"
                        f"PM: {str(p.get('pm_title', ''))[:50]}\n"
                    )
            else:
                lines = [f"<b>Matched Pairs ({len(eng.pairs)})</b>\n"]
                for p in eng.pairs[:limit]:
                    lines.append(
                        f"Score: {p.match_score:.0f}\n"
                        f"PF: {p.pf_market.title[:50]}\n"
                        f"PM: {p.pm_market.title[:50]}\n"
                    )

            if not lines[1:]:
                lines.append("No matched pairs yet. Try /refresh")

            await _send_chunks(msg, "\n".join(lines))

        @dp.message(Command("fees"))
        async def cmd_fees(msg: Message):
            if not self._allowed(msg):
                return
            from arb_bot.arb.fees import polymarket_fee_per_share
            cfg = eng.cfg
            pm_table = "\n".join(
                f"  p={p}: {polymarket_fee_per_share(p, cfg)*100:.4f}%"
                for p in [0.10, 0.25, 0.50, 0.75, 0.90]
            )
            text = (
                "<b>Fee Structures</b>\n\n"
                "<b>Polymarket (crypto markets)</b>\n"
                f"Formula: fee = {cfg.polymarket_fee_rate} × (p×(1-p))^{cfg.polymarket_fee_exponent}\n"
                f"Fee per share by price:\n{pm_table}\n\n"
                "<b>predict.fun</b>\n"
                "Model: taker fee at settlement\n"
                f"Fee rate: {cfg.predictfun_fee_rate*100:.1f}%\n"
                f"Effective payout: {(1-cfg.predictfun_fee_rate):.4f} per winning share\n"
            )
            await msg.answer(text, parse_mode="HTML")

        @dp.message(Command("refresh"))
        async def cmd_refresh(msg: Message):
            if not self._allowed(msg):
                return
            await msg.answer("Refreshing markets and scanning...")
            opps = await eng.scan_now(force_rematch=True)
            n = len(eng.last_opportunities)
            await msg.answer(
                f"Done. Pairs: {eng.n_pairs} | Opportunities (>{eng.cfg.min_arb_pct}%): {n}"
            )

        @dp.message(Command("set_min_arb"))
        async def cmd_set_min_arb(msg: Message):
            if not self._allowed(msg):
                return
            args = msg.text.split()
            if len(args) < 2:
                await msg.answer("Usage: /set_min_arb 0.5")
                return
            try:
                val = float(args[1])
                eng.cfg.min_arb_pct = val
                await msg.answer(f"Min arb threshold set to {val}%")
            except ValueError:
                await msg.answer("Invalid value. Use: /set_min_arb 0.5")

        # ── Restart ───────────────────────────────────────────────

        @dp.message(Command("restart"))
        async def cmd_restart(msg: Message):
            if not self._allowed(msg):
                return
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Yes, restart", callback_data="restart:confirm"),
                InlineKeyboardButton(text="❌ Cancel",       callback_data="restart:cancel"),
            ]])
            await msg.answer("Restart the bot process?", reply_markup=kb)

        @dp.callback_query(F.data.startswith("restart:"))
        async def cb_restart(cb: CallbackQuery):
            if not self._allowed(cb.message):
                await cb.answer()
                return
            action = cb.data.split(":")[1]
            if action == "cancel":
                await cb.message.edit_text("Restart cancelled.")
                await cb.answer()
                return
            await cb.message.edit_text("Restarting bot... will be back in ~5s.")
            await cb.answer()
            # Give Telegram time to deliver the message, then exec ourselves.
            # os.execv replaces the current process in-place (same PID),
            # so systemd keeps tracking it and no sudo is needed.
            asyncio.get_event_loop().call_later(
                1.5,
                lambda: os.execv(sys.executable, [sys.executable, "-m", "arb_bot.main"]),
            )

        # ── Reset simulation ──────────────────────────────────────

        @dp.message(Command("reset_sim"))
        async def cmd_reset_sim(msg: Message):
            if not self._allowed(msg):
                return
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Yes, reset sim", callback_data="reset_sim:confirm"),
                InlineKeyboardButton(text="❌ Cancel",         callback_data="reset_sim:cancel"),
            ]])
            open_n = len(eng.sim.open_positions) if eng.sim else 0
            closed_n = len(eng.sim.closed_positions) if eng.sim else 0
            await msg.answer(
                f"Reset simulation?\n\nThis will clear all in-memory positions "
                f"({open_n} open, {closed_n} closed) and truncate ClickHouse tables:\n"
                f"• arb_sim_positions\n• arb_opportunities\n• arb_simulations",
                reply_markup=kb,
            )

        @dp.callback_query(F.data.startswith("reset_sim:"))
        async def cb_reset_sim(cb: CallbackQuery):
            if not self._allowed(cb.message):
                await cb.answer()
                return
            action = cb.data.split(":")[1]
            if action == "cancel":
                await cb.message.edit_text("Reset cancelled.")
                await cb.answer()
                return
            # Reset in-memory simulation engine
            if eng.sim:
                eng.sim.reset()
            # Truncate ClickHouse tables
            if eng.db:
                eng.db.truncate_sim_data()
            await cb.message.edit_text(
                "✅ Simulation reset.\n"
                "All positions cleared, ClickHouse tables truncated."
            )
            await cb.answer()

        @dp.message(Command("sim_status"))
        async def cmd_sim_status(msg: Message):
            if not self._allowed(msg):
                return
            if eng.sim is None:
                await msg.answer("Simulation engine not running.")
                return
            s = eng.sim.summary()
            budget = s["budget"]
            exits = s.get("exits_by_reason", {})
            exits_str = " | ".join(f"{k}: {v}" for k, v in exits.items()) or "none"
            text = (
                "<b>Simulation Status</b>\n\n"
                f"Open positions: <b>{s['open']}</b>\n"
                f"Closed positions: {s['closed']}\n"
                f"Total: {s['total']}\n\n"
                f"<b>P&amp;L (closed)</b>\n"
                f"Total invested: ${s['total_invested_usd']:.2f}\n"
                f"Realized P&amp;L: <b>${s['total_pnl_usd']:+.4f}</b> ({s['pnl_pct']:+.4f}%)\n"
                f"Unrealized (est.): ${s['unrealized_usd']:+.4f}\n"
                f"Win rate: {s['win_rate']:.1f}% ({s['wins']}W/{s['losses']}L)\n"
                f"Exits: {exits_str}\n\n"
                f"<b>Budget</b>\n"
                f"PF: used ${budget['pf_used']:.0f} / ${budget['budget_per_side']:.0f}\n"
                f"PM: used ${budget['pm_used']:.0f} / ${budget['budget_per_side']:.0f}\n"
            )
            await msg.answer(text, parse_mode="HTML")

        @dp.message(Command("sim_positions"))
        async def cmd_sim_positions(msg: Message):
            if not self._allowed(msg):
                return
            if eng.sim is None:
                await msg.answer("Simulation engine not running.")
                return
            args = msg.text.split()
            show = args[1] if len(args) > 1 else "open"
            limit = int(args[2]) if len(args) > 2 and args[2].isdigit() else 10

            if show == "closed":
                positions = eng.sim.get_closed_positions(limit)
            else:
                positions = eng.sim.get_open_positions()

            if not positions:
                await msg.answer(f"No {show} positions.")
                return

            lines = [f"<b>{show.title()} Positions ({len(positions)})</b>\n"]
            for p in positions[:limit]:
                if show == "open":
                    lines.append(
                        f"<b>{p['id']}</b> [{p['coin']}] {p['pf_title'][:45]}\n"
                        f"  Dir: {p['direction']} | Entry arb: {p['entry_arb_pct']:+.3f}%\n"
                        f"  YES: {p['yes_entry_price']:.4f} | NO: {p['no_entry_price']:.4f}\n"
                        f"  Invested: ${p['yes_investment']+p['no_investment']:.2f}\n"
                    )
                else:
                    pnl = p.get("pnl_usd", 0)
                    pnl_pct = p.get("pnl_pct", 0)
                    sign = "✅" if pnl >= 0 else "❌"
                    lines.append(
                        f"{sign} <b>{p['id']}</b> [{p.get('coin','')}] {p['pf_title'][:45]}\n"
                        f"  Exit: {p.get('exit_reason','')} | P&L: ${pnl:+.4f} ({pnl_pct:+.3f}%)\n"
                    )
            await _send_chunks(msg, "\n".join(lines))

        @dp.message(Command("help"))
        async def cmd_help(msg: Message):
            if not self._allowed(msg):
                return
            text = (
                "<b>Commands</b>\n\n"
                "/start — welcome & status\n"
                "/status — system status\n"
                "/arb [N] — top N opportunities\n"
                "/simulate [budget] — simulate top trade\n"
                "/stats — historical statistics\n"
                "/budget — budget & P&amp;L\n"
                "/markets [N] — matched pairs\n"
                "/fees — fee structures\n"
                "/refresh — force rescan\n"
                "/set_min_arb &lt;pct&gt; — set min threshold\n"
                "/sim_status — long-running simulation P&amp;L\n"
                "/sim_positions [open|closed] [N] — positions list\n"
            )
            await msg.answer(text, parse_mode="HTML")

    async def start(self) -> None:
        await self._bot.set_my_commands([
            BotCommand(command="start", description="Welcome & status"),
            BotCommand(command="arb", description="Current opportunities"),
            BotCommand(command="simulate", description="Simulate top trade"),
            BotCommand(command="stats", description="Statistics"),
            BotCommand(command="budget", description="Budget & P&L"),
            BotCommand(command="markets", description="Matched pairs"),
            BotCommand(command="fees", description="Fee structures"),
            BotCommand(command="refresh", description="Force rescan"),
            BotCommand(command="set_min_arb", description="Set min threshold %"),
            BotCommand(command="sim_status", description="Simulation P&L summary"),
            BotCommand(command="sim_positions", description="Simulation positions"),
            BotCommand(command="reset_sim", description="Reset simulation (clear all positions)"),
            BotCommand(command="restart", description="Restart bot process"),
        ])
        log.info("Starting Telegram bot polling")
        await self._dp.start_polling(self._bot, allowed_updates=["message"])

    async def notify_opportunity(self, opp) -> None:
        """Send opportunity notification to all allowed users."""
        allowed = self._engine.cfg.telegram_allowed_users
        if not allowed:
            return  # no users configured → no push notifications
        text = (
            f"🚨 <b>Arbitrage opportunity!</b>\n\n"
            f"Market: {opp.pf_title[:60]}\n"
            f"Direction: {opp.direction}\n"
            f"Arb: <b>{opp.arb_pct:+.3f}%</b> | ${opp.arb_usd_per_100:.3f} per $100\n"
            f"PF ask: {opp.pf_yes_ask:.4f} | PM ask: {opp.pm_yes_ask:.4f}"
        )
        for uid in allowed:
            try:
                await self._bot.send_message(uid, text, parse_mode="HTML")
            except Exception as e:
                log.warning(f"Failed to notify {uid}: {e}")


def _explain_no_arb(snap: dict, n_pairs: int, min_pct: float) -> str:
    if snap["pf_markets"] == 0:
        return "predict.fun markets not loaded. Check API key or connectivity."
    if snap["pm_markets"] == 0:
        return "Polymarket markets not loaded. Check connectivity."
    if n_pairs == 0:
        return "No matching markets found. Use /refresh to re-match."
    if snap["pf_books"] == 0:
        return "predict.fun orderbooks not yet loaded. Wait for polling cycle."
    if snap["pm_books"] == 0:
        return "Polymarket orderbooks not yet loaded. Wait for WebSocket."
    return f"No markets exceed the {min_pct}% threshold. Use /set_min_arb to lower it."
