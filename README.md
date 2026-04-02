# predictfun arb bot

Arbitrage scanner between [predict.fun](https://predict.fun) and [Polymarket](https://polymarket.com) prediction markets.

Matches markets across both platforms via fuzzy title matching, detects price discrepancies after fees, and notifies via Telegram.

## Architecture

```
arb_bot/
├── feeds/          # WebSocket/REST connectors for predict.fun and Polymarket
├── arb/            # Market matching, fee calculation, arb detection, simulation
├── bot/            # Telegram bot (aiogram)
├── api/            # FastAPI status/query endpoints
├── db/             # ClickHouse storage
├── config.py       # Pydantic-settings config (loaded from .env)
├── engine.py       # Central orchestrator
└── main.py         # Entry point
```

## Requirements

- Python 3.11+
- [ClickHouse](https://clickhouse.com/) (optional — disables persistence if unavailable)
- Telegram bot token ([@BotFather](https://t.me/BotFather))
- predict.fun API key (via their Discord support)

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
# edit .env and fill in your values
```

## Configuration

All settings are read from `.env` (see `.env.example`):

| Variable | Description | Default |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Telegram bot token | required |
| `TELEGRAM_ALLOWED_USERS` | Comma-separated user IDs (empty = all) | — |
| `PREDICTFUN_API_KEY` | predict.fun API key | required |
| `PREDICTFUN_FEE_RATE` | Taker fee rate (e.g. `0.02` = 2%) | `0.02` |
| `CLICKHOUSE_HOST` | ClickHouse host | `localhost` |
| `CLICKHOUSE_PORT` | ClickHouse native port | `9010` |
| `CLICKHOUSE_DATABASE` | ClickHouse database | `default` |
| `API_HOST` / `API_PORT` | FastAPI bind address | `0.0.0.0:8765` |
| `MIN_ARB_PCT` | Minimum profit % to show opportunity | `0.3` |
| `BUDGET_PER_BET` | Simulation budget per bet | `100.0` |
| `TOTAL_BUDGET` | Total simulation budget | `100.0` |
| `MIN_MATCH_SCORE` | Fuzzy match threshold (0–100) | `65.0` |
| `MATCH_MAX_MARKETS` | Max markets to fetch per platform | `200` |

## Running

```bash
python -m arb_bot.main
```

The bot exposes:
- **Telegram**: `/scan`, `/opps`, `/stats`, `/sim` commands
- **HTTP API**: `http://localhost:8765` (status, opportunities, pairs)

## License

MIT
