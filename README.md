# Vouchers X Marketplace

Telegram voucher storefront, Aiogram customer bot, and a protected marketplace admin dashboard.

## Project layout

- `services/telegram-bot/` — Python 3.12, Aiogram 3, FastAPI health endpoint, and async SQLAlchemy worker
- `artifacts/api-server/` — Express API for the dashboard, order management, and bot button configuration
- `artifacts/vouchers-x-marketplace/` — React + Vite admin dashboard
- `lib/db/` — shared PostgreSQL schema and Drizzle tooling
- `lib/api-spec/` — OpenAPI contract and generated typed API clients

## Local development

1. Install Node.js 24, pnpm, Python 3.12, and `uv`.
2. Install JavaScript packages: `pnpm install --frozen-lockfile`.
3. Install Python packages from the root lock file: `uv sync --locked --python 3.12`.
4. Copy `.env.example` to a local environment file or configure the values in your development environment. Never commit real credentials.
5. Push the development database schema: `pnpm --filter @workspace/db run push`.
6. Start the services using the configured Replit workflows, or run:
   - `pnpm --filter @workspace/api-server run dev`
   - `pnpm --filter @workspace/vouchers-x-marketplace run dev`
   - `uv run --python 3.12 python services/telegram-bot/app.py`

The Telegram worker owns long polling for the bot token. Do not start a second worker with the same token. It uses a PostgreSQL advisory lock to refuse duplicate pollers.

## Bot button customization

Open the dashboard's **Bot Buttons** page to edit inline button labels, fallback emoji, Telegram Premium custom emoji IDs, and button colors. Changes are stored in PostgreSQL and picked up by the bot within two seconds without restarting the worker.

To find a custom emoji ID, send `/emoji` and a Telegram Premium emoji to the bot. The bot replies with its numeric ID. Paste that ID into the dashboard; leave the field blank to use the fallback emoji.

## Environment variables

See `.env.example` for variable names. Keep `TELEGRAM_BOT_TOKEN`, database credentials, and Clerk secrets in Replit Secrets or another secret manager. Do not put them in source control.

The bot requires `DATABASE_URL` and `TELEGRAM_BOT_TOKEN`. `PAYMENT_INSTRUCTIONS` and `SUPPORT_CONTACT` are optional customer-facing settings.

## Checks

- `pnpm run typecheck` — TypeScript workspace checks
- `pnpm --filter @workspace/api-spec run codegen` — regenerate typed clients after OpenAPI edits
- `uv run --python 3.12 python -m unittest discover -s services/telegram-bot -p 'test_*.py'` — Python bot tests

## Deploying the bot worker

`services/telegram-bot/render.yaml` contains a Render background-worker blueprint. Configure the required environment variables in the hosting provider's secret manager. Keep only one live poller for a given Telegram bot token.
