<p align="center">
  <img src="assets/logo.jpg" alt="Anvil logo" width="120" />
</p>

# Anvil

A Discord bot and SQLite work queue for `agy`. You drop an idea into `#ideas`, watch progress in `#work-log`, approve each stage in `#approvals`, and review separate improvement proposals from `agy` in `#proposals`.

## Channels

| Channel | What happens there |
| --- | --- |
| `#ideas` | You post an idea or task. Anvil queues it and starts `demand`. |
| `#work-log` | Live start, failure, and completion messages from `agy`. |
| `#approvals` | Stage gate for your queued jobs. Nothing advances until you click **Approve**. |
| `#proposals` | Separate gate for autonomous suggestions from `agy`. Read-only scans post here with **Approve Proposal** / **Reject Proposal**. Type `!scan` to run a check now. |

## Stages

Each queued job runs in its own folder under `PROJECTS_ROOT` and stops for your approval after each step:

1. `demand` — checks real complaints, competitors, and pricing; writes `DEMAND.md` and `landing/index.html`.
2. `build` — builds the MVP, wires Paddle or Stripe test mode, and runs tests.
3. `content` — writes high-intent search and comparison pages with JSON-LD schema.
4. `iterate` — implements feedback or an approved proposal from `#proposals`.

Every stage tells `agy` to apply `no-ai-slop` and `anti-ai-writing` to all names and copy.

## Setup

1. Create a Discord application and bot in the Discord Developer Portal. Enable **Message Content Intent**.
2. Create four channels in your server: `#ideas`, `#work-log`, `#approvals`, and `#proposals`.
3. Install dependencies and configure `.env`:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

4. Fill in `DISCORD_BOT_TOKEN`, the four channel IDs, and your `OWNER_USER_ID` in `.env`.
5. Start Anvil:

```bash
.venv/bin/python bot.py
```

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```
