"""Configuration via pydantic-settings (.env or env vars)."""
from __future__ import annotations

from typing import Optional
from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # ── Telegram ──────────────────────────────────────────────
    telegram_bot_token: str
    telegram_allowed_users: list[int] = Field(default_factory=list)

    # ── Predict.fun ───────────────────────────────────────────
    predictfun_api_key: Optional[str] = None
    predictfun_api_base: str = "https://api.predict.fun/v1"
    predictfun_ws_url: str = "wss://ws.predict.fun/ws"
    # Polling interval for predict.fun REST orderbook updates
    predictfun_poll_interval: float = 15.0
    # Taker fee rate charged at settlement (0.02 = 2%)
    # Set PREDICTFUN_FEE_RATE in .env once actual rate is known
    predictfun_fee_rate: float = 0.02

    # ── Polymarket ────────────────────────────────────────────
    polymarket_ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    polymarket_rest_url: str = "https://clob.polymarket.com"
    # Polymarket crypto fee params: fee = fee_rate * (p*(1-p))^fee_exp
    polymarket_fee_rate: float = 0.25
    polymarket_fee_exponent: int = 2

    # ── ClickHouse ────────────────────────────────────────────
    clickhouse_host: str = "localhost"
    clickhouse_port: int = 9010
    clickhouse_database: str = "default"

    # ── API server ────────────────────────────────────────────
    api_host: str = "0.0.0.0"
    api_port: int = 8765

    # ── Arbitrage logic ───────────────────────────────────────
    # Minimum profit % to show opportunity (after all fees)
    min_arb_pct: float = 0.3
    # Per-bet budget and total simulation budget
    budget_per_bet: float = 100.0
    total_budget: float = 100.0

    # ── Market matching ───────────────────────────────────────
    min_match_score: float = 65.0   # fuzzy-match threshold (0-100)
    match_max_markets: int = 200    # how many markets to pull per platform

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


_settings: Optional[Settings] = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings
