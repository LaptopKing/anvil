<p align="center">
  <img src="assets/logo.jpg" alt="Anvil logo" width="120" />
</p>

# Anvil

A Discord bot and SQLite work queue for CLI coding agents (`agy`, `claude`, `codex`, or any custom command). You drop an idea into `#ideas`, track per-idea stages in `#progress`, watch logs in `#work-log`, approve each stage in `#approvals`, and review separate improvement proposals in `#proposals`.

## Try It in 10 Seconds (No Discord Required)

Run the zero-config local demo to see idea routing, stage progression, and proposal approval in a temporary workspace:

```bash
python3 cli.py demo
```

```text
ANVIL DEMO · zero-config local walkthrough (temp workspace, no Discord needed)
======================================================================================
1. IDEA ROUTING (auto-detects project & pipeline)
  • 'fix stripe webhook signature check in billing-api'
    -> mode=feature  target=billing-api  (matched specs/memory for `billing-api` (score=11))
  • '$ launch a paid team analytics add-on for web-dashboard'
    -> mode=product  target=web-dashboard  (matched specs/memory for `web-dashboard` (score=11))
  • 'build a brand new cli tool for database backups'
    -> mode=feature  target=(confirm -> build-a-brand-new-cli-tool-for-database)  (no clear existing project match)

2. QUEUE & STAGE APPROVAL
  ID   STATUS             PROGRESS    STAGE    PROJECT            IDEA
  ------------------------------------------------------------------------------------
  #2   queued             [■■] 2/2    iterate  billing-api        [Proposal #1 | bugfix] Add idempotency …
  #1   queued             [■■] 2/2    iterate  billing-api        fix stripe webhook signature check in b…

3. AUTONOMOUS PROPOSAL -> ITERATE JOB
  • Proposal #1 [bugfix] Add idempotency key check on invoice retry -> approved (queued Job #2)
  • Counts: queued=2 awaiting_approval=0 done=0
```

You can also inspect and manage your local queue directly from the terminal (`--json` supported on all commands):

| Command | What it does |
| --- | --- |
| `python3 cli.py status` | Show queue counts and recent jobs |
| `python3 cli.py route "<idea>"` | Dry-run project & pipeline auto-detection |
| `python3 cli.py enqueue "<idea>"` | Route and enqueue an idea locally |
| `python3 cli.py run <id>` | Execute a queued job's current stage locally |
| `python3 cli.py approve <id>` | Approve a job awaiting stage approval |
| `python3 cli.py proposals` | List autonomous improvement proposals |
| `python3 cli.py doctor` | Check `.env`, `PROJECTS_ROOT`, `queue.db`, and agent CLI |

## Channels

| Channel | What happens there |
| --- | --- |
| `#ideas` | You post an idea, task, or attached images (screenshots, UI mockups, sketches—with or without text). Anvil saves images to `.anvil-attachments/` and starts `demand`. |
| `#progress` | One live-updated progress bar per idea (`[■■□□] 2/4`), stage checklist, and elapsed time. |
| `#work-log` | Online/offline notices and live start, failure, and completion updates. |
| `#approvals` | Stage gate for your queued jobs. Renders Markdown natively and attaches `.md` files when long. |
| `#proposals` | Separate gate for two-tier suggestions (bugs/security/UX fixes first, then researched product/performance improvements). Type `!scan`, `!scan <project>`, or `!scan <project> --deep`. |

## Auto-Detection & Two Modes in `#ideas`

When you post in `#ideas`, Anvil reads project specs (`AGENTS.md`, `CLAUDE.md`, `README.md`, `DEMAND.md`, `pyproject.toml`, `package.json`) in `PROJECTS_ROOT`, queries `cephalo` (if installed), and runs a lightweight `agy` route check when needed so fixes and features land in the right existing project instead of spawning unwanted new folders:

- **Default (`feature` mode):** Runs `build` → `iterate` in the matched project folder.
- **Ambiguous or new ideas:** If the route check isn't confident or thinks an idea is a brand-new project, Anvil pauses in the `#ideas` thread and lets you pick an existing project from a dropdown, click **Create new**, or reply with a project name, `!new <name>`, or `!cancel`.
- **Paid product (`product` mode):** Triggers automatically on monetization/validation phrasing (or when prefixed with `!product ` or `$ `), running `demand` → `build` → `content` → `iterate`.
- **Manual overrides:** Prefix with `<folder>: <task>` to force an existing folder, `!new <name>: <task>` to explicitly create a new project folder, `!product ` / `$ ` for `product` mode, or `!fast ` / `!deep ` to control reasoning effort.
- **Thread follow-ups:** Each `#ideas` message opens a Discord thread tied to its `agy` conversation (`--conversation`), so replying in the thread resumes the session.

## Stages

Each queued job runs in its own folder under `PROJECTS_ROOT` (`~/projects` on Linux, `~/Projects` on macOS and Windows by default) and stops for your approval after each step:

1. `demand` *(product mode only)* — enforces software-only (no physical hardware or inventory), checks real complaints, competitor prices, and where to find the first 10 buyers, then writes `DEMAND.md` and `landing/index.html`.
2. `build` — implements the feature/fix in an existing repo or builds the MVP (wiring Paddle or Stripe if `DEMAND.md` exists), and runs tests.
3. `content` *(product mode only)* — writes high-intent search and comparison pages with JSON-LD schema.
4. `iterate` — implements feedback or an approved proposal from `#proposals`.

## Image Prompts

You can attach `.png`, `.jpg`, `.jpeg`, `.webp`, or `.gif` images to any message in `#ideas` (or send an image by itself without text):

- Anvil downloads the files into `<project>/.anvil-attachments/` and adds their local paths to the prompt.
- Useful for UI mockups, competitor screenshots, error screenshots, or whiteboard sketches you want the agent to inspect before writing code.

## Agent Harnesses

Set `AGENT_HARNESS` in `.env` to pick which CLI runs your queue:

- `agy` (default) — runs `agy -p` with `--mode accept-edits --sandbox` for stages and `--mode plan --disable-slash-commands --effort low --print-timeout 120s` for bounded read-only proposals.
- `claude` — runs `claude -p` with `--permission-mode acceptEdits` for stages and `--permission-mode plan` for proposals.
- `codex` — runs `codex exec --full-auto` for stages and `--sandbox read-only` for proposals.
- `custom` — runs whatever command template you set in `AGENT_CMD` and `AGENT_PROPOSAL_CMD` using `{prompt}`, `{work_dir}`, and `{schema}`.

## Quota & Controls

- **Background proposal scans are disabled by default** (`ENABLE_AUTO_PROPOSAL_SCAN=false`, `PROPOSAL_SCAN_MINUTES=0`). Even when enabled, scans skip unchanged projects, skip projects with pending proposals, cap each sweep (`PROPOSAL_MAX_PER_SCAN=3`), and halt immediately with a 5-hour backoff (`QUOTA_BACKOFF_MINUTES=300`) on any `429` / `RESOURCE_EXHAUSTED` quota error.
- **Commands in `#ideas` / `#proposals`:** `!status`, `!pause`, `!resume`, and `!scan [project] [--deep]`.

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
