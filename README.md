<p align="center">
  <img src="assets/logo.jpg" alt="Anvil logo" width="120" />
</p>

# Anvil

A Discord bot and SQLite work queue for CLI coding agents (`agy`, `claude`, `codex`, or any custom command). You drop an idea into `#ideas`, track per-idea stages in `#progress`, watch logs in `#work-log`, approve each stage in `#approvals`, and review separate improvement proposals in `#proposals`.

## Channels

| Channel | What happens there |
| --- | --- |
| `#ideas` | You post an idea or task. Anvil creates a folder in `PROJECTS_ROOT` and starts `demand`. |
| `#progress` | One live-updated progress bar per idea (`[■■□□] 2/4`), stage checklist, and elapsed time. |
| `#work-log` | Online/offline notices and live start, failure, and completion updates. |
| `#approvals` | Stage gate for your queued jobs. Renders Markdown natively and attaches `.md` files when long. |
| `#proposals` | Separate gate for read-only improvement suggestions. Click **Approve Proposal** to queue an `iterate` job, or type `!scan` to run a check now. |

## Stages

Each queued job runs in its own folder under `PROJECTS_ROOT` (`~/projects` on Linux, `~/Projects` on macOS and Windows by default) and stops for your approval after each step:

1. `demand` — checks real complaints, competitors, and pricing; writes `DEMAND.md` and `landing/index.html`.
2. `build` — builds the MVP, wires Paddle or Stripe test mode, and runs tests.
3. `content` — writes high-intent search and comparison pages with JSON-LD schema.
4. `iterate` — implements feedback or an approved proposal from `#proposals`.

## Agent Harnesses

Set `AGENT_HARNESS` in `.env` to pick which CLI runs your queue:

- `agy` (default) — runs `agy -p` in `--mode auto --sandbox` for stages and `--mode plan` for read-only proposals.
- `claude` — runs `claude -p` with `--permission-mode acceptEdits` for stages and `--permission-mode plan` for proposals.
- `codex` — runs `codex exec --full-auto` for stages and `--sandbox read-only` for proposals.
- `custom` — runs whatever command template you set in `AGENT_CMD` and `AGENT_PROPOSAL_CMD` using `{prompt}`, `{work_dir}`, and `{schema}`.

## Setup

1. Create a Discord application and bot in the Discord Developer Portal. Enable **Message Content Intent**.
2. Create five channels in your server: `#ideas`, `#progress`, `#work-log`, `#approvals`, and `#proposals`.
3. Install dependencies and copy `.env.example` to `.env`:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

4. Fill in `.env` using this template (`.env.example`):

```dotenv
DISCORD_BOT_TOKEN=
IDEAS_CHANNEL_ID=
WORK_LOG_CHANNEL_ID=
APPROVALS_CHANNEL_ID=
PROPOSALS_CHANNEL_ID=
PROGRESS_CHANNEL_ID=
OWNER_USER_ID=

# Leave blank to use ~/projects on Linux or ~/Projects on macOS and Windows
PROJECTS_ROOT=

# Supported harnesses: agy, claude, codex, custom
AGENT_HARNESS=agy
AGENT_CMD=
AGENT_PROPOSAL_CMD=

PROPOSAL_SCAN_MINUTES=60
```

5. Start Anvil:

```bash
.venv/bin/python bot.py
```

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```
