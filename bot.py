"""Anvil Discord bot: #ideas queue, #work-log stream, #progress tracker, #approvals, and #proposals."""

from __future__ import annotations

import asyncio
import io
import os
import re
import shutil
import signal
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

import discord
from discord.ext import tasks
from dotenv import load_dotenv

from db import PIPELINES, STAGES, Job, QueueDB
from router import detect_idea_route, list_project_summaries, slugify_project_name
from runner import (
    classify_idea_project,
    compute_project_fingerprint,
    get_git_change_report,
    git_commit_all,
    git_push_current_branch,
    is_quota_error,
    is_timeout_error,
    resolve_projects_root,
    run_stage,
    scan_project_for_proposal,
)

load_dotenv()

TOKEN = os.environ["DISCORD_BOT_TOKEN"]
IDEAS_CHANNEL_ID = int(os.environ["IDEAS_CHANNEL_ID"])
WORK_LOG_CHANNEL_ID = int(os.environ["WORK_LOG_CHANNEL_ID"])
APPROVALS_CHANNEL_ID = int(os.environ["APPROVALS_CHANNEL_ID"])
PROPOSALS_CHANNEL_ID = int(os.environ["PROPOSALS_CHANNEL_ID"])
PROGRESS_CHANNEL_ID = (
    int(os.environ["PROGRESS_CHANNEL_ID"])
    if os.environ.get("PROGRESS_CHANNEL_ID", "").strip()
    else None
)
OWNER_USER_ID = int(os.environ["OWNER_USER_ID"]) if os.environ.get("OWNER_USER_ID") else None
PROJECTS_ROOT = resolve_projects_root()
ENABLE_AUTO_PROPOSAL_SCAN = (
    os.environ.get("ENABLE_AUTO_PROPOSAL_SCAN", "").strip().lower()
    in ("1", "true", "yes", "on")
)
_RAW_SCAN_MINUTES = int(os.environ.get("PROPOSAL_SCAN_MINUTES", "0") or "0")
PROPOSAL_SCAN_MINUTES = (
    max(60, _RAW_SCAN_MINUTES) if (ENABLE_AUTO_PROPOSAL_SCAN and _RAW_SCAN_MINUTES > 0) else 0
)
PROPOSAL_COOLDOWN_HOURS = max(1, int(os.environ.get("PROPOSAL_COOLDOWN_HOURS", "24") or "24"))
PROPOSAL_GROWTH_COOLDOWN_HOURS = max(
    24, int(os.environ.get("PROPOSAL_GROWTH_COOLDOWN_HOURS", "72") or "72")
)
PROPOSAL_MAX_PER_SCAN = max(1, int(os.environ.get("PROPOSAL_MAX_PER_SCAN", "3") or "3"))
QUOTA_BACKOFF_MINUTES = max(15, int(os.environ.get("QUOTA_BACKOFF_MINUTES", "300") or "300"))
MAX_CONCURRENT_JOBS = max(1, int(os.environ.get("MAX_CONCURRENT_JOBS", "3") or "3"))
MAX_SELF_HEAL_ATTEMPTS = max(0, int(os.environ.get("MAX_SELF_HEAL_ATTEMPTS", "2") or "2"))
SILENT_THREAD_UPDATES = (
    os.environ.get("SILENT_THREAD_UPDATES", "true").strip().lower()
    in ("1", "true", "yes", "on")
)
ANVIL_DIR = Path(__file__).resolve().parent
DB_PATH = Path(__file__).parent / "queue.db"

EMBED_DESC_LIMIT = 3900


IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov")
EVIDENCE_EXTENSIONS = IMAGE_EXTENSIONS + VIDEO_EXTENSIONS
MAX_EVIDENCE_BYTES = 25 * 1024 * 1024

CATEGORY_META: dict[str, tuple[str, discord.Color]] = {
    "bug": ("BUG", discord.Color.red()),
    "security": ("SECURITY", discord.Color.dark_red()),
    "ui_ux": ("UI/UX", discord.Color.magenta()),
    "performance": ("PERFORMANCE", discord.Color.gold()),
    "feature": ("FEATURE", discord.Color.teal()),
}


def format_proposal_badge(category: str) -> tuple[str, discord.Color]:
    key = category.strip().lower()
    if key in CATEGORY_META:
        return CATEGORY_META[key]
    label = (category.strip() or "improvement").upper()
    return (label, discord.Color.blurple())


_MEDIA_EXT_PATTERN = "|".join(ext.lstrip(".") for ext in EVIDENCE_EXTENSIONS)
_FILE_URI_RE = re.compile(r"file://([^\s)>\]\"'`]+)", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")
_PATH_TOKEN_RE = re.compile(
    rf"(?:^|[\s`\"'(])((?:~|/(?!/))[^\s`\"'()<>]+\.(?:{_MEDIA_EXT_PATTERN}))(?=$|[\s`\"'),.:;!?])",
    re.IGNORECASE,
)


def _clean_media_candidate(raw: str) -> str:
    cleaned = unquote(raw.strip())
    for sep in ("#", "?"):
        if sep in cleaned:
            cleaned = cleaned.split(sep, 1)[0]
    return cleaned.strip()


def extract_media_paths_from_output(output: str) -> list[str]:
    """Extract unique local image/video paths referenced in agent markdown output."""
    if not output:
        return []
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        cleaned = _clean_media_candidate(raw)
        if not cleaned or cleaned.startswith(("http://", "https://")):
            return
        if not cleaned.lower().endswith(EVIDENCE_EXTENSIONS):
            return
        if cleaned not in seen:
            seen.add(cleaned)
            candidates.append(cleaned)

    for match in _FILE_URI_RE.finditer(output):
        _add(match.group(1))
    for match in _MD_LINK_RE.finditer(output):
        target = match.group(1)
        if target.lower().startswith("file://"):
            target = target[7:]
        _add(target)
    for match in _PATH_TOKEN_RE.finditer(output):
        _add(match.group(1))

    return candidates


_OPTION_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:(?:Option|Choice)\s+)?(\d{1,2})(?:\*\*)?[.):]\s+(.+?)\s*$",
    re.IGNORECASE,
)
_EXPLICIT_OPTION_PREFIX_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:Option|Choice)\s+(\d{1,2})(?:\*\*)?[.):]\s+(.+?)\s*$",
    re.IGNORECASE,
)
_DECISION_CONTEXT_RE = re.compile(
    r"\b(?:options?|choices?|pick(?:\s+one|\s+an?\s+option|\s+a\s+\w+)?|"
    r"choose(?:\s+one|\s+an?\s+option|\s+a\s+\w+)?|select\s+an?\s+option|"
    r"which\s+(?:one|option|choice|direction|approach|variant|style|design)|"
    r"decision\s+needed|your\s+pick)\b",
    re.IGNORECASE,
)
_NON_DECISION_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s+)?(?:\*\*)?(?:why\b|what\s+changed\b|changes\b|"
    r"verification\b|summary\b|findings\b|issues\b|root\s+cause\b|"
    r"how\s+it\s+works\b|tests?\b|files\b)",
    re.IGNORECASE,
)
_HEADING_LINE_RE = re.compile(r"^\s*#{1,6}\s+\S")
_MD_FILE_LINK_RE = re.compile(r"!?\[[^\]]*\]\(file://[^)]+\)")
_MD_INLINE_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]+\)")


def _clean_option_label(raw: str) -> str:
    text = _MD_FILE_LINK_RE.sub("", raw)
    text = _MD_INLINE_LINK_RE.sub(r"\1", text)
    text = re.sub(r"[*_`]+", "", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(":").strip()
    return text[:92]


def extract_decision_options(output: str) -> list[tuple[str, str]]:
    """Extract sequential numbered decision options for Discord Select menus.

    Only triggers when items use an explicit `Option N:` / `Choice N:` prefix or
    appear under a decision/options heading or prompt, avoiding false positives
    on ordinary numbered lists in stage summaries.
    """
    if not output:
        return []
    options: list[tuple[str, str]] = []
    expected_num = 1
    in_code_block = False
    in_decision_context = False

    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue

        is_heading = bool(_HEADING_LINE_RE.match(line))
        if is_heading and options:
            if len(options) >= 2:
                break
            options = []
            expected_num = 1

        match = _OPTION_LINE_RE.match(line)
        if match:
            num = int(match.group(1))
            is_explicit_prefix = bool(_EXPLICIT_OPTION_PREFIX_RE.match(line))
            if not options:
                if num != 1 or not (is_explicit_prefix or in_decision_context):
                    continue
            elif num != expected_num:
                if len(options) >= 2:
                    break
                options = []
                expected_num = 1
                if num != 1 or not (is_explicit_prefix or in_decision_context):
                    continue

            label = _clean_option_label(match.group(2))
            if not label:
                continue
            options.append((str(num), label))
            expected_num += 1
            if len(options) >= 25:
                break
            continue

        if stripped:
            if _NON_DECISION_HEADING_RE.match(line):
                in_decision_context = False
            elif _DECISION_CONTEXT_RE.search(line):
                in_decision_context = True
            elif is_heading:
                in_decision_context = False

    return options if len(options) >= 2 else []


def collect_evidence_files(
    evidence_paths: list[str] | tuple[str, ...],
    project_dir: Path,
    *,
    max_files: int = 4,
) -> tuple[list[discord.File], str | None]:
    """Build Discord attachments for valid local screenshot/video evidence files."""
    files: list[discord.File] = []
    first_image_name: str | None = None
    seen_resolved: set[Path] = set()
    allowed_roots = (project_dir.resolve(), Path("/tmp").resolve())

    for raw in evidence_paths:
        if len(files) >= max_files:
            break
        candidate = Path(str(raw).strip()).expanduser()
        if not candidate.is_absolute():
            candidate = project_dir / candidate
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen_resolved:
            continue
        if not any(resolved == root or root in resolved.parents for root in allowed_roots):
            continue
        if not resolved.is_file() or not resolved.name.lower().endswith(EVIDENCE_EXTENSIONS):
            continue
        try:
            if resolved.stat().st_size > MAX_EVIDENCE_BYTES:
                continue
        except OSError:
            continue

        seen_resolved.add(resolved)
        files.append(discord.File(resolved, filename=resolved.name))
        if first_image_name is None and resolved.name.lower().endswith(IMAGE_EXTENSIONS):
            first_image_name = resolved.name

    return files, first_image_name


def collect_proposal_evidence_files(
    evidence_paths: list[str] | tuple[str, ...],
    project_dir: Path,
) -> tuple[list[discord.File], str | None]:
    """Build Discord attachments for up to 4 proposal evidence files."""
    return collect_evidence_files(evidence_paths, project_dir, max_files=4)


def is_image_attachment(att: discord.Attachment) -> bool:
    if att.content_type and att.content_type.startswith("image/"):
        return True
    return att.filename.lower().endswith(IMAGE_EXTENSIONS)


def _slugify(text: str) -> str:
    return slugify_project_name(text)


def _clip_inline(text: str, limit: int = 200) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3] + "..."


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins:02d}m {secs:02d}s"
    return f"{mins:02d}m {secs:02d}s"


def format_progress_embed(
    job: Job,
    elapsed_s: float | None = None,
    note: str = "",
) -> discord.Embed:
    """Build a per-idea progress bar embed for #progress."""
    stages = PIPELINES.get(job.pipeline, STAGES)
    idx = stages.index(job.stage)
    completed = len(stages) if job.status == "done" else idx
    active = 1 if job.status in ("running", "awaiting_approval") else 0
    filled = min(len(stages), completed + active)
    bar = "■" * filled + "□" * (len(stages) - filled)

    status_label = job.status.replace("_", " ").upper()
    dir_label = job.work_dir or "(awaiting project selection)"
    lines: list[str] = [
        f"**Task:** {_clip_inline(job.idea, 240)}",
        f"**Mode:** `{job.pipeline}` · **Dir:** `{dir_label}`",
        f"**Progress:** `[{bar}]` {filled}/{len(stages)} · `{job.stage}` · **[{status_label}]**",
    ]
    if elapsed_s is not None:
        lines.append(f"**Elapsed:** {_format_elapsed(elapsed_s)}")

    stage_lines: list[str] = []
    for i, stage_name in enumerate(stages):
        if job.status == "done" or i < idx:
            mark = "**[DONE]**"
        elif i == idx and job.status == "running":
            mark = "**[RUNNING]**"
        elif i == idx and job.status == "awaiting_approval":
            mark = "**[AWAITING]**"
        elif i == idx and job.status in ("failed", "rejected"):
            mark = "**[FAILED]**"
        else:
            mark = "[PENDING]"
        stage_lines.append(f"{mark} `{stage_name}`")
    lines.append("\n".join(stage_lines))

    if note:
        lines.append(f"**Latest:** {_clip_inline(note, 280)}")

    color_map = {
        "done": discord.Color.green(),
        "running": discord.Color.gold(),
        "awaiting_project": discord.Color.blue(),
        "awaiting_approval": discord.Color.orange(),
        "failed": discord.Color.red(),
        "rejected": discord.Color.red(),
    }
    return discord.Embed(
        title=f"Job #{job.id} Progress",
        description="\n\n".join(lines),
        color=color_map.get(job.status, discord.Color.blurple()),
    )


def summarize_for_discord(body: str, budget: int) -> str:
    """Condense long markdown into key headings/bullets so it reads cleanly on mobile."""
    if len(body) <= budget:
        return body

    key_lines: list[str] = []
    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith(("#", "- ", "* ", "1.", "2.", "3.", "4.", "5.")):
            key_lines.append(stripped)

    summary = "\n".join(key_lines) if len("\n".join(key_lines)) >= 80 else body
    if len(summary) <= budget:
        return summary

    cut = summary.rfind("\n", 0, max(200, budget))
    if cut < 200:
        cut = budget
    return summary[:cut].rstrip()


def build_output_payload(
    title: str,
    header: str,
    output: str,
    color: discord.Color,
    filename: str = "stage-output.md",
) -> tuple[discord.Embed, discord.File | None]:
    """Render concise Markdown in an Embed, attaching the full .md if longer."""
    body = output.strip() or "(no output)"
    budget = EMBED_DESC_LIMIT - len(header) - 80
    attachment: discord.File | None = None

    if len(body) <= budget:
        desc = f"{header}\n\n{body}"
    else:
        excerpt = summarize_for_discord(body, budget)
        desc = (
            f"{header}\n\n{excerpt}\n\n"
            f"*Summary shown ({len(body)} chars total) — full text attached as `{filename}`.*"
        )
        attachment = discord.File(io.BytesIO(body.encode("utf-8")), filename=filename)

    return discord.Embed(title=title, description=desc, color=color), attachment


def format_git_report_embed(job: Job, report: dict[str, object]) -> discord.Embed:
    """Build a concise git change report embed for #approvals."""
    branch = str(report.get("branch", "HEAD"))
    created = list(report.get("created") or [])  # type: ignore[arg-type]
    modified = list(report.get("modified") or [])  # type: ignore[arg-type]
    deleted = list(report.get("deleted") or [])  # type: ignore[arg-type]
    diff_stat = str(report.get("diff_stat") or "")

    sections: list[str] = [
        f"**Dir:** `{job.work_dir}` · **Branch:** `{branch}`",
    ]
    if created:
        items = "\n".join(f"- `{p}`" for p in created[:12])
        extra = f"\n- *...and {len(created) - 12} more*" if len(created) > 12 else ""
        sections.append(f"**Created ({len(created)}):**\n{items}{extra}")
    if modified:
        items = "\n".join(f"- `{p}`" for p in modified[:12])
        extra = f"\n- *...and {len(modified) - 12} more*" if len(modified) > 12 else ""
        sections.append(f"**Modified ({len(modified)}):**\n{items}{extra}")
    if deleted:
        items = "\n".join(f"- `{p}`" for p in deleted[:10])
        sections.append(f"**Deleted ({len(deleted)}):**\n{items}")
    if diff_stat:
        sections.append(f"**Diff Stat:**\n```text\n{diff_stat[:900]}\n```")

    desc = "\n\n".join(sections)[:EMBED_DESC_LIMIT]
    return discord.Embed(
        title=f"Job #{job.id} **[GIT COMMIT]** — Commit changes?",
        description=desc,
        color=discord.Color.blurple(),
    )


def _disable_view_for_interaction(
    interaction: discord.Interaction, fallback_view: discord.ui.View
) -> discord.ui.View:
    """Disable all components on the interacted message (works even after bot restart)."""
    msg = getattr(interaction, "message", None)
    if msg is not None and isinstance(getattr(msg, "components", None), list):
        try:
            rebuilt = discord.ui.View.from_message(msg, timeout=None)
            for child in rebuilt.children:
                child.disabled = True  # type: ignore[attr-defined]
            return rebuilt
        except Exception:
            pass
    for child in fallback_view.children:
        child.disabled = True  # type: ignore[attr-defined]
    return fallback_view


class GitPushView(discord.ui.View):
    """Push/Skip buttons in #approvals after committing a job."""

    def __init__(self, bot: AnvilBot, job: Job, remote_name: str) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.job = job
        self.remote_name = remote_name
        self.add_item(
            discord.ui.Button(
                label="Push",
                style=discord.ButtonStyle.green,
                custom_id=f"anvil:git_push:{job.id}:{remote_name[:50]}",
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Skip",
                style=discord.ButtonStyle.secondary,
                custom_id=f"anvil:git_push_skip:{job.id}",
            )
        )

    def _is_authorized(self, interaction: discord.Interaction) -> bool:
        return OWNER_USER_ID is None or interaction.user.id == OWNER_USER_ID

    async def _on_push(self, interaction: discord.Interaction) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can push.", ephemeral=True)
            return
        await interaction.response.defer()
        disabled_view = _disable_view_for_interaction(interaction, self)
        ok, output = await asyncio.to_thread(
            git_push_current_branch, Path(self.job.work_dir), self.remote_name
        )
        status = "**[PUSHED]**" if ok else "**[PUSH FAILED]**"
        await interaction.edit_original_response(
            content=f"{status} `{self.remote_name}` for Job #{self.job.id}:\n```text\n{output[:1200]}\n```",
            view=disabled_view,
        )

    async def _on_skip(self, interaction: discord.Interaction) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can skip.", ephemeral=True)
            return
        disabled_view = _disable_view_for_interaction(interaction, self)
        await interaction.response.edit_message(
            content=f"Skipped push for Job #{self.job.id}.",
            view=disabled_view,
        )


class GitCommitView(discord.ui.View):
    """Commit/Skip buttons in #approvals when a finished job has git changes."""

    def __init__(self, bot: AnvilBot, job: Job) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.job = job
        self.add_item(
            discord.ui.Button(
                label="Commit",
                style=discord.ButtonStyle.green,
                custom_id=f"anvil:git_commit:{job.id}",
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Skip",
                style=discord.ButtonStyle.secondary,
                custom_id=f"anvil:git_commit_skip:{job.id}",
            )
        )

    def _is_authorized(self, interaction: discord.Interaction) -> bool:
        return OWNER_USER_ID is None or interaction.user.id == OWNER_USER_ID

    async def _on_commit(self, interaction: discord.Interaction) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can commit.", ephemeral=True)
            return
        await interaction.response.defer()
        disabled_view = _disable_view_for_interaction(interaction, self)
        commit_msg = f"Anvil Job #{self.job.id}: {_clip_inline(self.job.idea, 64)}"
        ok, output, remote_name = await asyncio.to_thread(
            git_commit_all, Path(self.job.work_dir), commit_msg
        )
        if not ok:
            await interaction.edit_original_response(
                content=f"**[COMMIT FAILED]** Job #{self.job.id}:\n```text\n{output[:1200]}\n```",
                view=disabled_view,
            )
            return

        await interaction.edit_original_response(
            content=f"**[COMMITTED]** Job #{self.job.id}:\n```text\n{output[:1200]}\n```",
            view=disabled_view,
        )
        if remote_name:
            approvals = self.bot.get_channel(APPROVALS_CHANNEL_ID)
            if isinstance(approvals, discord.abc.Messageable):
                push_embed = discord.Embed(
                    title=f"Job #{self.job.id} **[GIT PUSH]** — Push to `{remote_name}`?",
                    description=f"**Dir:** `{self.job.work_dir}`\n**Commit:** `{commit_msg}`",
                    color=discord.Color.teal(),
                )
                await approvals.send(
                    embed=push_embed,
                    view=GitPushView(self.bot, self.job, remote_name),
                )

    async def _on_skip(self, interaction: discord.Interaction) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can skip.", ephemeral=True)
            return
        disabled_view = _disable_view_for_interaction(interaction, self)
        await interaction.response.edit_message(
            content=f"Skipped git commit for Job #{self.job.id}.",
            view=disabled_view,
        )


REJECT_OPTION_VALUE = "__reject__"


class _DecisionOptionSelect(discord.ui.Select):
    """Dropdown in #approvals to pick one of the agent's listed options."""

    def __init__(self, job_id: int, options: list[tuple[str, str]]) -> None:
        select_options = [
            discord.SelectOption(
                label=f"{num}. {label}"[:100],
                value=f"{num}. {label}"[:100],
            )
            for num, label in options[:25]
        ]
        super().__init__(
            placeholder="Pick an option (or Approve/Reject below)...",
            min_values=1,
            max_values=1,
            options=select_options,
            row=0,
            custom_id=f"anvil:opt:{job_id}",
        )


class ApprovalView(discord.ui.View):
    """Approve/Reject buttons (plus optional decision picker) in #approvals."""

    def __init__(
        self,
        bot: AnvilBot,
        job_id: int,
        options: list[tuple[str, str]] | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.db = bot.db
        self.job_id = job_id
        if options and len(options) >= 2:
            self.add_item(_DecisionOptionSelect(job_id, options))
        self.add_item(
            discord.ui.Button(
                label="Approve",
                style=discord.ButtonStyle.green,
                row=1,
                custom_id=f"anvil:approve:{job_id}",
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Reject",
                style=discord.ButtonStyle.red,
                row=1,
                custom_id=f"anvil:reject:{job_id}",
            )
        )

    def _is_authorized(self, interaction: discord.Interaction) -> bool:
        return OWNER_USER_ID is None or interaction.user.id == OWNER_USER_ID

    async def handle_option_select(
        self, interaction: discord.Interaction, chosen: str
    ) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message(
                "Only the owner can select an option.", ephemeral=True
            )
            return

        if chosen == REJECT_OPTION_VALUE:
            await self._reject_job(interaction)
            return

        current = self.db.get(self.job_id)
        if not current or current.status != "awaiting_approval":
            await interaction.response.send_message(
                f"Job #{self.job_id} is no longer awaiting approval.", ephemeral=True
            )
            return

        updated = self.db.queue_followup(
            self.job_id,
            f"Selected option: {chosen}\nProceed with this option.",
        )
        if not updated:
            await interaction.response.send_message(
                f"Job #{self.job_id} could not be queued.", ephemeral=True
            )
            return

        disabled_view = _disable_view_for_interaction(interaction, self)

        await interaction.response.edit_message(
            content=(
                f"Selected **{chosen}** by {interaction.user.mention}. "
                f"Queued follow-up on stage `{updated.stage}`."
            ),
            view=disabled_view,
        )
        await self.bot.sync_progress(updated, note=f"Selected: {chosen}")
        self.bot._schedule_dispatch()
        if updated.thread_id:
            thread = self.bot.get_channel(updated.thread_id)
            if isinstance(thread, discord.abc.Messageable):
                await thread.send(
                    f"Selected **{chosen}** in `#approvals` — queued follow-up.",
                    silent=SILENT_THREAD_UPDATES,
                )

    async def _on_approve(self, interaction: discord.Interaction) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can approve.", ephemeral=True)
            return

        updated = self.db.approve(self.job_id)
        if not updated:
            await interaction.response.send_message(
                f"Job #{self.job_id} is no longer awaiting approval.", ephemeral=True
            )
            return

        disabled_view = _disable_view_for_interaction(interaction, self)

        status_line = (
            f"Approved by {interaction.user.mention}. Job #{updated.id} is finished (`done`)."
            if updated.status == "done"
            else f"Approved by {interaction.user.mention}. Queued stage `{updated.stage}`."
        )
        await interaction.response.edit_message(content=status_line, view=disabled_view)
        await self.bot.sync_progress(updated)
        if updated.status == "queued":
            self.bot._schedule_dispatch()
        elif updated.status == "done":
            await self.bot.offer_git_commit(updated)

    async def _on_reject(self, interaction: discord.Interaction) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can reject.", ephemeral=True)
            return
        await self._reject_job(interaction)

    async def _reject_job(self, interaction: discord.Interaction) -> None:
        updated = self.db.reject(self.job_id, f"Rejected by {interaction.user.name}")
        if not updated:
            await interaction.response.send_message(
                f"Job #{self.job_id} is no longer awaiting approval.", ephemeral=True
            )
            return

        disabled_view = _disable_view_for_interaction(interaction, self)

        await interaction.response.edit_message(
            content=f"Rejected by {interaction.user.mention}. Job #{updated.id} stopped.",
            view=disabled_view,
        )
        await self.bot.sync_progress(updated, note=f"Rejected by {interaction.user.name}")


class ProposalView(discord.ui.View):
    """Approve/Reject buttons in #proposals for autonomous improvement suggestions."""

    def __init__(self, bot: AnvilBot, proposal_id: int) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.db = bot.db
        self.proposal_id = proposal_id
        self.add_item(
            discord.ui.Button(
                label="Approve Proposal",
                style=discord.ButtonStyle.green,
                custom_id=f"anvil:prop_approve:{proposal_id}",
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Reject Proposal",
                style=discord.ButtonStyle.red,
                custom_id=f"anvil:prop_reject:{proposal_id}",
            )
        )

    def _is_authorized(self, interaction: discord.Interaction) -> bool:
        return OWNER_USER_ID is None or interaction.user.id == OWNER_USER_ID

    async def _on_approve(self, interaction: discord.Interaction) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can approve.", ephemeral=True)
            return

        result = self.db.approve_proposal(self.proposal_id)
        if not result:
            await interaction.response.send_message(
                f"Proposal #{self.proposal_id} is no longer pending.", ephemeral=True
            )
            return

        prop, job = result
        disabled_view = _disable_view_for_interaction(interaction, self)

        await interaction.response.edit_message(
            content=(
                f"Approved proposal **#{prop.id}** ({prop.title}). "
                f"Queued as Job **#{job.id}** (`{job.stage}`)."
            ),
            view=disabled_view,
        )
        await self.bot.sync_progress(job)
        self.bot._schedule_dispatch()

    async def _on_reject(self, interaction: discord.Interaction) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can reject.", ephemeral=True)
            return

        prop = self.db.reject_proposal(self.proposal_id)
        if not prop:
            await interaction.response.send_message(
                f"Proposal #{self.proposal_id} is no longer pending.", ephemeral=True
            )
            return

        disabled_view = _disable_view_for_interaction(interaction, self)

        await interaction.response.edit_message(
            content=f"Rejected proposal **#{prop.id}** ({prop.title}).",
            view=disabled_view,
        )


class _ProjectSelect(discord.ui.Select):
    def __init__(self, job_id: int, project_names: list[str]) -> None:
        options = [
            discord.SelectOption(label=name[:100], value=name[:100])
            for name in project_names[:25]
        ]
        super().__init__(
            placeholder="Pick an existing project...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"anvil:route_pick:{job_id}",
        )


class ProjectRouteView(discord.ui.View):
    """Interactive project picker / new-project confirmation in an #ideas thread."""

    def __init__(
        self,
        bot: AnvilBot,
        job_id: int,
        project_names: list[str],
        suggested_slug: str,
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.job_id = job_id
        self.suggested_slug = slugify_project_name(suggested_slug)
        if project_names:
            self.add_item(_ProjectSelect(job_id, project_names))

        self.add_item(
            discord.ui.Button(
                label=f"Create new: {self.suggested_slug[:50]}",
                style=discord.ButtonStyle.primary,
                custom_id=f"anvil:route_new:{job_id}:{self.suggested_slug[:50]}",
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Cancel",
                style=discord.ButtonStyle.danger,
                custom_id=f"anvil:route_cancel:{job_id}",
            )
        )

    def _is_authorized(self, interaction: discord.Interaction) -> bool:
        return OWNER_USER_ID is None or interaction.user.id == OWNER_USER_ID

    async def handle_pick_existing(
        self, interaction: discord.Interaction, project_name: str
    ) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message(
                "Only the owner can choose a project.", ephemeral=True
            )
            return
        chosen_dir = AnvilBot._resolve_existing_project_dir(project_name)
        if chosen_dir is None:
            await interaction.response.send_message(
                f"Project `{project_name}` no longer exists in `{PROJECTS_ROOT}`.",
                ephemeral=True,
            )
            return
        updated = await self.bot._finalize_project_assignment(
            self.job_id, chosen_dir, is_new=False
        )
        if not updated:
            await interaction.response.send_message(
                f"Job #{self.job_id} is no longer awaiting project selection.",
                ephemeral=True,
            )
            return
        disabled_view = _disable_view_for_interaction(interaction, self)
        await interaction.response.edit_message(
            content=(
                f"Assigned to existing project `{chosen_dir.name}` by {interaction.user.mention}. "
                f"Queued Job **#{updated.id}** (`{updated.pipeline}` at `{updated.stage}`)."
            ),
            view=disabled_view,
        )

    async def _on_create_new(self, interaction: discord.Interaction) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message(
                "Only the owner can create a project.", ephemeral=True
            )
            return
        chosen_dir = PROJECTS_ROOT / self.suggested_slug
        updated = await self.bot._finalize_project_assignment(
            self.job_id, chosen_dir, is_new=True
        )
        if not updated:
            await interaction.response.send_message(
                f"Job #{self.job_id} is no longer awaiting project selection.",
                ephemeral=True,
            )
            return
        disabled_view = _disable_view_for_interaction(interaction, self)
        await interaction.response.edit_message(
            content=(
                f"Created new project `{chosen_dir.name}` by {interaction.user.mention}. "
                f"Queued Job **#{updated.id}** (`{updated.pipeline}` at `{updated.stage}`)."
            ),
            view=disabled_view,
        )

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message(
                "Only the owner can cancel this job.", ephemeral=True
            )
            return
        cancelled = self.bot.db.cancel_awaiting_project(
            self.job_id, reason=f"Cancelled by {interaction.user}"
        )
        if not cancelled:
            await interaction.response.send_message(
                f"Job #{self.job_id} is no longer awaiting project selection.",
                ephemeral=True,
            )
            return
        disabled_view = _disable_view_for_interaction(interaction, self)
        await interaction.response.edit_message(
            content=f"Cancelled Job **#{cancelled.id}** by {interaction.user.mention}.",
            view=disabled_view,
        )
        await self.bot.sync_progress(cancelled, note="Cancelled during project selection.")


class AnvilBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.db = QueueDB(DB_PATH)
        self._dispatch_lock = asyncio.Lock()
        self._active_tasks: dict[int, asyncio.Task[None]] = {}
        self._active_work_dirs: dict[int, str] = {}
        self._scan_lock = asyncio.Lock()
        self._announced_online = False
        self._shutting_down = False
        self._queue_paused = False
        self._quota_backoff_until: datetime | None = None
        self._interrupted_jobs: list[Job] = []

    def _load_quota_backoff(self) -> datetime | None:
        raw = self.db.get_state("quota_backoff_until")
        if not raw:
            return None
        try:
            until = datetime.fromisoformat(raw)
        except ValueError:
            self.db.set_state("quota_backoff_until", None)
            return None
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) >= until:
            self.db.set_state("quota_backoff_until", None)
            return None
        return until

    def _clear_quota_backoff(self) -> None:
        self._quota_backoff_until = None
        self.db.set_state("quota_backoff_until", None)

    def _is_in_quota_backoff(self) -> bool:
        if self._quota_backoff_until is None:
            return False
        if datetime.now(timezone.utc) >= self._quota_backoff_until:
            self._clear_quota_backoff()
            return False
        return True

    def _activate_quota_backoff(self) -> datetime:
        until = datetime.now(timezone.utc) + timedelta(minutes=QUOTA_BACKOFF_MINUTES)
        self._quota_backoff_until = until
        self.db.set_state("quota_backoff_until", until.isoformat())
        return until

    async def setup_hook(self) -> None:
        self._quota_backoff_until = self._load_quota_backoff()
        self._interrupted_jobs = self.db.requeue_interrupted_running_jobs()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(
                sig, lambda s=sig: asyncio.create_task(self.graceful_shutdown(s))
            )
        self.process_queue.start()
        if PROPOSAL_SCAN_MINUTES > 0:
            self.scan_for_proposals.change_interval(minutes=PROPOSAL_SCAN_MINUTES)
            self.scan_for_proposals.start()

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Route persistent anvil:* component interactions even after bot restarts."""
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data
        if not isinstance(data, dict):
            return
        custom_id = str(data.get("custom_id", ""))
        if not custom_id.startswith("anvil:"):
            return

        parts = custom_id.split(":", 3)
        if len(parts) < 3:
            return
        action = parts[1]
        try:
            target_id = int(parts[2])
        except ValueError:
            return

        if action == "approve":
            await ApprovalView(self, target_id)._on_approve(interaction)
        elif action == "reject":
            await ApprovalView(self, target_id)._on_reject(interaction)
        elif action == "opt":
            values = data.get("values") or []
            if values:
                await ApprovalView(self, target_id).handle_option_select(
                    interaction, str(values[0])
                )
        elif action == "prop_approve":
            await ProposalView(self, target_id)._on_approve(interaction)
        elif action == "prop_reject":
            await ProposalView(self, target_id)._on_reject(interaction)
        elif action == "route_pick":
            values = data.get("values") or []
            if values:
                await ProjectRouteView(self, target_id, [], "").handle_pick_existing(
                    interaction, str(values[0])
                )
        elif action == "route_new":
            slug = parts[3] if len(parts) > 3 else ""
            await ProjectRouteView(self, target_id, [], slug)._on_create_new(interaction)
        elif action == "route_cancel":
            await ProjectRouteView(self, target_id, [], "")._on_cancel(interaction)
        elif action == "git_commit":
            job = self.db.get(target_id)
            if job:
                await GitCommitView(self, job)._on_commit(interaction)
            else:
                await interaction.response.send_message(
                    f"Job #{target_id} not found.", ephemeral=True
                )
        elif action == "git_commit_skip":
            job = self.db.get(target_id)
            if job:
                await GitCommitView(self, job)._on_skip(interaction)
            else:
                await interaction.response.send_message(
                    f"Job #{target_id} not found.", ephemeral=True
                )
        elif action == "git_push":
            remote = parts[3] if len(parts) > 3 else "origin"
            job = self.db.get(target_id)
            if job:
                await GitPushView(self, job, remote)._on_push(interaction)
            else:
                await interaction.response.send_message(
                    f"Job #{target_id} not found.", ephemeral=True
                )
        elif action == "git_push_skip":
            job = self.db.get(target_id)
            if job:
                await GitPushView(self, job, "")._on_skip(interaction)
            else:
                await interaction.response.send_message(
                    f"Job #{target_id} not found.", ephemeral=True
                )

    async def on_ready(self) -> None:
        print(f"Anvil connected as {self.user}")
        if not self._announced_online:
            self._announced_online = True
            scan_mode = (
                f"auto-scan every {PROPOSAL_SCAN_MINUTES}m (max {PROPOSAL_MAX_PER_SCAN}/sweep)"
                if PROPOSAL_SCAN_MINUTES > 0
                else "auto-scan disabled (use !scan)"
            )
            work_log = self.get_channel(WORK_LOG_CHANNEL_ID)
            if isinstance(work_log, discord.abc.Messageable):
                await work_log.send(f"Anvil is online ({scan_mode}).")
                if self._interrupted_jobs:
                    ids = ", ".join(f"#{j.id}" for j in self._interrupted_jobs)
                    await work_log.send(
                        f"Re-queued interrupted running job(s) on startup: {ids}."
                    )
                if self._is_in_quota_backoff() and self._quota_backoff_until:
                    await work_log.send(
                        f"Quota backoff active until `{self._quota_backoff_until.isoformat()}` "
                        "(queued items will wait, or run `!resume`)."
                    )
            for job in self._interrupted_jobs:
                await self.sync_progress(job, note="Re-queued after bot restart.")

    async def _perform_safe_restart(
        self, message: discord.Message | None = None, *, reexec: bool = True
    ) -> list[Job]:
        """Safely pause dispatch, cancel active tasks, re-queue running jobs, and restart."""
        self._shutting_down = True
        self.process_queue.cancel()
        self.scan_for_proposals.cancel()
        active = list(self._active_tasks.values())
        for task in active:
            task.cancel()
        if active:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*active, return_exceptions=True),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                pass
        requeued = self.db.requeue_interrupted_running_jobs("Re-queued by safe !restart.")
        for job in requeued:
            await self.sync_progress(job, note="Re-queued by safe !restart.")
        summary = (
            f"Safely restarting Anvil — re-queued {len(requeued)} running job(s). "
            "All unfinished queued jobs will resume automatically once online."
        )
        if message is not None:
            await message.reply(summary)
        else:
            work_log = self.get_channel(WORK_LOG_CHANNEL_ID)
            if isinstance(work_log, discord.abc.Messageable):
                await work_log.send(summary)
        if reexec:
            await self.close()
            os.execv(sys.executable, [sys.executable, *sys.argv])
        return requeued

    async def graceful_shutdown(self, sig: signal.Signals) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        print(f"Received {sig.name}, shutting down...")
        self.process_queue.cancel()
        self.scan_for_proposals.cancel()
        for task in list(self._active_tasks.values()):
            task.cancel()
        try:
            work_log = self.get_channel(WORK_LOG_CHANNEL_ID)
            if isinstance(work_log, discord.abc.Messageable) and not self.is_closed():
                await asyncio.wait_for(
                    work_log.send("Anvil is shutting down and will not be available."),
                    timeout=5.0,
                )
        except Exception as exc:
            print(f"Could not send shutdown notice: {exc}")
        await self.close()

    async def sync_progress(
        self,
        job: Job,
        elapsed_s: float | None = None,
        note: str = "",
    ) -> None:
        if PROGRESS_CHANNEL_ID is None:
            return
        channel = self.get_channel(PROGRESS_CHANNEL_ID)
        if not isinstance(channel, discord.abc.Messageable):
            return

        embed = format_progress_embed(job, elapsed_s=elapsed_s, note=note)
        if job.progress_message_id:
            try:
                msg = await channel.fetch_message(job.progress_message_id)
                await msg.edit(embed=embed)
                return
            except discord.HTTPException:
                pass

        sent = await channel.send(embed=embed)
        self.db.set_progress_message_id(job.id, sent.id)

    async def offer_git_commit(self, job: Job) -> None:
        """If job.work_dir is a dirty git repo, ask in #approvals to commit (then push)."""
        report = await asyncio.to_thread(get_git_change_report, Path(job.work_dir))
        if not report:
            return
        approvals = self.get_channel(APPROVALS_CHANNEL_ID)
        if not isinstance(approvals, discord.abc.Messageable):
            return
        embed = format_git_report_embed(job, report)
        await approvals.send(embed=embed, view=GitCommitView(self, job))

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if OWNER_USER_ID is not None and message.author.id != OWNER_USER_ID:
            return

        content = message.content.strip()
        if message.channel.id in (IDEAS_CHANNEL_ID, PROPOSALS_CHANNEL_ID):
            if content == "!status":
                counts = self.db.status_counts()
                backoff_note = (
                    f"active until {self._quota_backoff_until.isoformat()}"
                    if self._is_in_quota_backoff() and self._quota_backoff_until
                    else "none"
                )
                scan_note = (
                    f"every {PROPOSAL_SCAN_MINUTES}m (max {PROPOSAL_MAX_PER_SCAN}/run)"
                    if PROPOSAL_SCAN_MINUTES > 0
                    else "disabled"
                )
                await message.reply(
                    f"**Queue:** {'PAUSED' if self._queue_paused else 'active'} · "
                    f"queued={counts['queued']}, running={counts['running']}, "
                    f"awaiting_project={counts['awaiting_project']}, "
                    f"awaiting_approval={counts['awaiting_approval']}, "
                    f"pending_proposals={counts['pending_proposals']}\n"
                    f"**Auto-scan:** {scan_note} · **Quota backoff:** {backoff_note}"
                )
                return
            if content == "!pause":
                self._queue_paused = True
                await message.reply("Queue worker paused. Use `!resume` to resume.")
                return
            if content == "!resume":
                self._queue_paused = False
                self._clear_quota_backoff()
                await message.reply("Queue worker resumed and quota backoff cleared.")
                self._schedule_dispatch()
                return
            if content == "!restart":
                await self._perform_safe_restart(message)
                return

        if message.channel.id == PROPOSALS_CHANNEL_ID and (
            content == "!scan" or content.startswith("!scan ")
        ):
            raw_args = content[len("!scan") :].split()
            deep = any(arg in ("--deep", "--research") for arg in raw_args)
            target_parts = [arg for arg in raw_args if arg not in ("--deep", "--research")]
            target = " ".join(target_parts).strip() or None
            if self._is_in_quota_backoff():
                await message.reply(
                    "In quota backoff after an earlier rate-limit error. Run `!resume` first if your quota reset."
                )
                return
            mode_label = " (deep research)" if deep else ""
            await message.reply(
                f"Scanning `{target}`{mode_label} for proposals..."
                if target
                else f"Scanning up to {PROPOSAL_MAX_PER_SCAN} project(s){mode_label} for proposals..."
            )
            summary = await self._run_proposal_scan(
                target_project=target, force=target is not None, deep=deep
            )
            await message.reply(summary)
            return

        if isinstance(message.channel, discord.Thread):
            job = self.db.get_by_thread(message.channel.id)
            if job is not None:
                await self._handle_thread_followup(message, job)
                return

        if message.channel.id != IDEAS_CHANNEL_ID:
            return

        raw_idea = message.content.strip()
        image_attachments = [att for att in message.attachments if is_image_attachment(att)]
        if not raw_idea and not image_attachments:
            return

        route = detect_idea_route(raw_idea, PROJECTS_ROOT)
        pipeline = route.pipeline
        idea = route.task
        slug_source = idea or image_attachments[0].filename
        base_idea_text = idea or "Analyze the attached image(s) and propose next steps."

        chosen_dir: Path | None = route.project_dir
        route_reason = route.reason
        needs_confirmation = route.needs_confirmation
        suggested_slug = route.suggested_slug or _slugify(slug_source)
        ordered_candidates: list[str] = list(route.candidates)

        if chosen_dir is None or needs_confirmation:
            summaries = list_project_summaries(PROJECTS_ROOT)
            async with message.channel.typing():
                check = await classify_idea_project(
                    base_idea_text,
                    PROJECTS_ROOT,
                    summaries,
                )
            resolved_check_dir = (
                self._resolve_existing_project_dir(check.project)
                if check.project
                else None
            )
            if (
                not check.error
                and not check.is_new_project
                and check.confidence == "high"
                and resolved_check_dir is not None
            ):
                chosen_dir = resolved_check_dir
                needs_confirmation = False
                route_reason = f"route check matched `{resolved_check_dir.name}` ({check.reason})"
            else:
                needs_confirmation = True
                if check.suggested_name:
                    suggested_slug = slugify_project_name(check.suggested_name)
                if check.reason:
                    route_reason = check.reason
                elif check.error:
                    route_reason = f"{route.reason} (route check unavailable: {_clip_inline(check.error, 80)})"
                preferred: list[str] = []
                if resolved_check_dir is not None:
                    preferred.append(resolved_check_dir.name)
                if route.project_dir is not None and route.project_dir.name not in preferred:
                    preferred.append(route.project_dir.name)
                for name, _ in summaries:
                    if name not in preferred:
                        preferred.append(name)
                for name in ordered_candidates:
                    if name not in preferred:
                        preferred.append(name)
                ordered_candidates = preferred[:25]

        if not needs_confirmation and chosen_dir is not None:
            saved_paths = await self._save_attachments(message, chosen_dir, image_attachments)
            full_idea = self._build_idea_with_attachments(base_idea_text, saved_paths)
            job = self.db.enqueue(
                idea=full_idea,
                work_dir=str(chosen_dir),
                pipeline=pipeline,
                effort=route.effort,
            )
            img_note = f" with {len(saved_paths)} image(s)" if saved_paths else ""
            effort_note = f", effort=`{route.effort}`" if route.effort else ""
            wait_note = ""
            if self._is_in_quota_backoff() and self._quota_backoff_until:
                wait_note = (
                    f" Waiting in queue for quota reset until `{self._quota_backoff_until.isoformat()}` "
                    "(or `!resume`)."
                )
            elif self._queue_paused:
                wait_note = " Queue is paused (use `!resume` when ready)."
            queued_msg = (
                f"Queued job **#{job.id}** (`{job.pipeline}`, {route_reason}{effort_note}){img_note} "
                f"at stage `{job.stage}` (`{chosen_dir}`). Reply in this thread anytime to steer or follow up."
                f"{wait_note}"
            )
            try:
                thread = await message.create_thread(
                    name=f"Job #{job.id} — {_clip_inline(idea or slug_source, 60)}"
                )
                self.db.set_thread_id(job.id, thread.id)
                await thread.send(queued_msg, silent=SILENT_THREAD_UPDATES)
            except discord.HTTPException:
                await message.reply(queued_msg)
            await self.sync_progress(job)
            self._schedule_dispatch()
            return

        staging_dir = PROJECTS_ROOT / ".anvil-inbox" / str(message.id)
        saved_paths = await self._save_attachments(message, staging_dir, image_attachments)
        full_idea = self._build_idea_with_attachments(base_idea_text, saved_paths)
        job = self.db.enqueue(
            idea=full_idea,
            work_dir="",
            pipeline=pipeline,
            effort=route.effort,
            status="awaiting_project",
        )
        view = ProjectRouteView(
            self,
            job.id,
            ordered_candidates,
            suggested_slug=suggested_slug,
        )
        prompt_msg = (
            f"Needs project selection for Job **#{job.id}** (`{job.pipeline}`): {route_reason}.\n"
            f"Pick an existing project below, click **Create new: `{suggested_slug}`**, "
            "or reply in this thread with a project name, `!new <name>`, or `!cancel`."
        )
        try:
            thread = await message.create_thread(
                name=f"Job #{job.id} — {_clip_inline(idea or slug_source, 60)}"
            )
            self.db.set_thread_id(job.id, thread.id)
            await thread.send(prompt_msg, view=view, silent=SILENT_THREAD_UPDATES)
        except discord.HTTPException:
            await message.reply(prompt_msg, view=view)
        await self.sync_progress(job, note="Awaiting project selection...")

    async def _save_attachments(
        self,
        message: discord.Message,
        work_dir: Path,
        image_attachments: list[discord.Attachment],
    ) -> list[Path]:
        saved_paths: list[Path] = []
        if image_attachments:
            att_dir = work_dir / ".anvil-attachments"
            att_dir.mkdir(parents=True, exist_ok=True)
            for idx, att in enumerate(image_attachments, start=1):
                safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", att.filename) or f"image-{idx}.png"
                dest = att_dir / f"{message.id}-{idx}-{safe_name}"
                await att.save(dest)
                saved_paths.append(dest)
        return saved_paths

    @staticmethod
    def _build_idea_with_attachments(text: str, saved_paths: list[Path]) -> str:
        if not saved_paths:
            return text
        refs = "\n".join(f"- {p}" for p in saved_paths)
        return f"{text}\n\nAttached images (inspect these files):\n{refs}"

    @staticmethod
    def _resolve_existing_project_dir(name: str) -> Path | None:
        cleaned = name.strip()
        if (
            not cleaned
            or cleaned in (".", "..")
            or cleaned.startswith(".")
            or "/" in cleaned
            or "\\" in cleaned
            or not PROJECTS_ROOT.is_dir()
        ):
            return None
        direct = PROJECTS_ROOT / cleaned
        if direct.is_dir():
            return direct
        lowered = cleaned.lower()
        for child in PROJECTS_ROOT.iterdir():
            if child.is_dir() and not child.name.startswith(".") and child.name.lower() == lowered:
                return child
        return None

    async def _finalize_project_assignment(
        self,
        job_id: int,
        chosen_dir: Path,
        is_new: bool = False,
    ) -> Job | None:
        job = self.db.get(job_id)
        if not job or job.status != "awaiting_project":
            return None
        if is_new:
            chosen_dir.mkdir(parents=True, exist_ok=True)
        updated_idea = job.idea
        inbox_dir = PROJECTS_ROOT / ".anvil-inbox"
        inbox_marker = str(inbox_dir)
        if inbox_marker in updated_idea:
            inbox_root = inbox_dir.resolve()
            dest_att_dir = chosen_dir / ".anvil-attachments"
            new_lines: list[str] = []
            for line in updated_idea.splitlines():
                if line.startswith("- ") and inbox_marker in line:
                    src = Path(line[2:].strip())
                    try:
                        resolved_src = src.resolve()
                    except OSError:
                        resolved_src = None
                    if (
                        resolved_src is not None
                        and inbox_root in resolved_src.parents
                        and resolved_src.is_file()
                    ):
                        dest_att_dir.mkdir(parents=True, exist_ok=True)
                        dest = dest_att_dir / resolved_src.name
                        shutil.move(str(resolved_src), str(dest))
                        new_lines.append(f"- {dest}")
                        continue
                new_lines.append(line)
            updated_idea = "\n".join(new_lines)
        updated = self.db.assign_project(job_id, str(chosen_dir), idea=updated_idea)
        if updated:
            await self.sync_progress(updated, note=f"Assigned to {chosen_dir.name}, queued...")
            self._schedule_dispatch()
        return updated

    async def _handle_thread_followup(self, message: discord.Message, job: Job) -> None:
        raw = message.content.strip()
        image_attachments = [att for att in message.attachments if is_image_attachment(att)]
        if not raw and not image_attachments:
            return
        if job.status == "awaiting_project":
            lowered = raw.lower()
            if lowered in ("!cancel", "cancel"):
                cancelled = self.db.cancel_awaiting_project(
                    job.id, reason=f"Cancelled by {message.author}"
                )
                if cancelled:
                    await self.sync_progress(cancelled, note="Cancelled during project selection.")
                    await message.reply(f"Cancelled Job **#{job.id}**.")
                return
            if lowered == "!new" or lowered.startswith("!new "):
                name_part = raw[4:].strip()
                slug = _slugify(name_part or job.idea)
                updated = await self._finalize_project_assignment(
                    job.id, PROJECTS_ROOT / slug, is_new=True
                )
                if updated:
                    await message.reply(
                        f"Created new project `{slug}` and queued Job **#{updated.id}** (`{updated.pipeline}` at `{updated.stage}`)."
                    )
                return
            existing = self._resolve_existing_project_dir(raw)
            if existing is not None:
                updated = await self._finalize_project_assignment(
                    job.id, existing, is_new=False
                )
                if updated:
                    await message.reply(
                        f"Assigned to `{existing.name}` and queued Job **#{updated.id}** (`{updated.pipeline}` at `{updated.stage}`)."
                    )
                return
            await message.reply(
                f"Project `{raw}` not found in `{PROJECTS_ROOT}`. "
                f"Pick an existing project from the menu above, or reply `!new {_slugify(raw)}` to create a new project."
            )
            return

        saved_paths = await self._save_attachments(
            message, Path(job.work_dir), image_attachments
        )
        followup_text = self._build_idea_with_attachments(
            raw or "Inspect the attached image(s) and continue.",
            saved_paths,
        )
        if job.status in ("queued", "running"):
            queued_next = self.db.enqueue(
                idea=followup_text,
                work_dir=job.work_dir,
                stage=job.stage,
                pipeline=job.pipeline,
                effort=job.effort,
                thread_id=job.thread_id,
                conversation_id=job.conversation_id,
            )
            await message.reply(
                f"Queued next turn as Job **#{queued_next.id}** (`{queued_next.stage}`) "
                "— it will start right away when the current turn finishes."
            )
            await self.sync_progress(queued_next, note="Queued behind active turn...")
            self._schedule_dispatch()
            return

        updated = self.db.queue_followup(job.id, followup_text)
        if not updated:
            await message.reply(
                f"Job **#{job.id}** is currently `{job.status}` and could not be queued."
            )
            return
        await message.reply(
            f"Queued follow-up on Job **#{job.id}** (`{updated.stage}`"
            + (", resuming `agy` conversation)." if updated.conversation_id else ").")
        )
        await self.sync_progress(updated, note="Follow-up queued...")
        self._schedule_dispatch()

    def _schedule_dispatch(self) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._dispatch_queue())
        except RuntimeError:
            pass

    async def _dispatch_queue(self) -> None:
        if (
            self._queue_paused
            or self._is_in_quota_backoff()
            or self._shutting_down
        ):
            return

        async with self._dispatch_lock:
            while (
                len(self._active_tasks) < MAX_CONCURRENT_JOBS
                and not self._queue_paused
                and not self._is_in_quota_backoff()
                and not self._shutting_down
            ):
                busy_dirs = {d for d in self._active_work_dirs.values() if d}
                job = self.db.claim_next_queued(exclude_work_dirs=busy_dirs)
                if not job:
                    break
                if not job.conversation_id and job.thread_id:
                    latest_conv = self.db.latest_thread_conversation_id(job.thread_id)
                    if latest_conv:
                        self.db.set_conversation_id(job.id, latest_conv)
                        job = self.db.get(job.id) or job
                self._active_work_dirs[job.id] = job.work_dir
                task = asyncio.create_task(self._run_claimed_job(job))
                self._active_tasks[job.id] = task

    @tasks.loop(seconds=5)
    async def process_queue(self) -> None:
        await self._dispatch_queue()

    async def _run_claimed_job(self, job: Job) -> None:
        try:
            work_log = self.get_channel(WORK_LOG_CHANNEL_ID)
            approvals = self.get_channel(APPROVALS_CHANNEL_ID)

            if isinstance(work_log, discord.abc.Messageable):
                await work_log.send(
                    f"Started job **#{job.id}** (`{job.stage}`): {job.idea}"
                )
            await self.sync_progress(job, elapsed_s=0.0, note="Starting...")

            thread = self.get_channel(job.thread_id) if job.thread_id else None
            stream_msg: discord.Message | None = None
            stream_history: list[str] = []
            if isinstance(thread, discord.abc.Messageable):
                try:
                    stream_msg = await thread.send(
                        f"**[{job.stage.upper()}]** Running... (`00m 00s`)",
                        silent=SILENT_THREAD_UPDATES,
                    )
                except discord.HTTPException:
                    stream_msg = None

            async def _on_progress(elapsed_s: float, latest_line: str) -> None:
                fresh = self.db.get(job.id) or job
                await self.sync_progress(fresh, elapsed_s=elapsed_s, note=latest_line)
                if stream_msg is not None:
                    if latest_line and (not stream_history or stream_history[-1] != latest_line):
                        stream_history.append(_clip_inline(latest_line, 180))
                        if len(stream_history) > 8:
                            del stream_history[:-8]
                    lines_block = "\n".join(f"- {entry}" for entry in stream_history)
                    body = (
                        f"**[{job.stage.upper()}]** Running (`{_format_elapsed(elapsed_s)}`)\n"
                        + (lines_block if lines_block else "- Waiting for agent output...")
                    )
                    try:
                        await stream_msg.edit(content=body[:1950])
                    except discord.HTTPException:
                        pass

            attempt = 0
            recovery_note = ""
            while True:
                ok, output, conv_id = await run_stage(
                    job,
                    on_progress=_on_progress,
                    recovery_note=recovery_note,
                )
                if conv_id and conv_id != (job.conversation_id or ""):
                    self.db.set_conversation_id(job.id, conv_id)
                    job = self.db.get(job.id) or job
                if ok or is_quota_error(output) or attempt >= MAX_SELF_HEAL_ATTEMPTS:
                    break
                attempt += 1
                recovery_note = output[-1500:]
                kind = "timeout" if is_timeout_error(output) else "failure"
                heal_msg = (
                    f"**[SELF-HEAL {attempt}/{MAX_SELF_HEAL_ATTEMPTS}]** Job **#{job.id}** "
                    f"(`{job.stage}`) hit a {kind} — diagnosing and retrying automatically..."
                )
                await self.sync_progress(
                    job, note=f"Self-healing ({attempt}/{MAX_SELF_HEAL_ATTEMPTS})..."
                )
                if isinstance(work_log, discord.abc.Messageable):
                    await work_log.send(heal_msg)
                if isinstance(thread, discord.abc.Messageable):
                    await thread.send(heal_msg, silent=SILENT_THREAD_UPDATES)

            thread = self.get_channel(job.thread_id) if job.thread_id else None

            if not ok:
                if is_quota_error(output):
                    until = self._activate_quota_backoff()
                    if stream_msg is not None:
                        try:
                            await stream_msg.edit(
                                content=f"**[{job.stage.upper()}]** **[PAUSED — QUOTA LIMIT]**"
                            )
                        except discord.HTTPException:
                            pass
                    requeued_job = (
                        self.db.requeue_job(
                            job.id,
                            reason=f"Paused (quota/rate limit): {output[:500]}",
                        )
                        or job
                    )
                    await self.sync_progress(
                        requeued_job,
                        note=f"Waiting for quota reset until {until.isoformat()} (re-queued).",
                    )
                    quota_msg = (
                        f"Quota/rate-limit reached on job **#{job.id}** (`{job.stage}`). "
                        f"Re-queued **#{job.id}** (not failed) and paused queue dispatch until "
                        f"`{until.isoformat()}` (or `!resume`). Keep adding ideas — they will stay queued."
                    )
                    for dest in (work_log, thread):
                        if isinstance(dest, discord.abc.Messageable):
                            await dest.send(
                                quota_msg,
                                **({"silent": SILENT_THREAD_UPDATES} if dest is thread else {}),
                            )
                    return

                if stream_msg is not None:
                    try:
                        await stream_msg.edit(content=f"**[{job.stage.upper()}]** **[FAILED]**")
                    except discord.HTTPException:
                        pass
                self.db.mark_failed(job.id, output)
                failed_job = self.db.get(job.id) or job
                await self.sync_progress(failed_job, note=output)
                embed, attachment = build_output_payload(
                    title=f"Job #{job.id} failed at {job.stage}",
                    header=f"**Idea:** {_clip_inline(job.idea, 240)}",
                    output=output,
                    color=discord.Color.red(),
                    filename=f"job-{job.id}-{job.stage}-error.md",
                )
                for dest in (work_log, thread):
                    if isinstance(dest, discord.abc.Messageable):
                        kwargs: dict[str, object] = {"embed": embed}
                        if dest is thread:
                            kwargs["silent"] = SILENT_THREAD_UPDATES
                        if attachment is not None:
                            kwargs["file"] = discord.File(
                                io.BytesIO(output.strip().encode("utf-8")),
                                filename=f"job-{job.id}-{job.stage}-error.md",
                            )
                        await dest.send(**kwargs)  # type: ignore[arg-type]
                return

            if stream_msg is not None:
                try:
                    await stream_msg.edit(content=f"**[{job.stage.upper()}]** **[DONE]**")
                except discord.HTTPException:
                    pass
            self.db.mark_awaiting_approval(job.id, output)
            awaiting_job = self.db.get(job.id) or job
            await self.sync_progress(awaiting_job, note="Waiting for approval in #approvals.")

            media_paths = extract_media_paths_from_output(output)
            work_path = Path(job.work_dir)

            if isinstance(thread, discord.abc.Messageable):
                t_embed, t_att = build_output_payload(
                    title=f"Job #{job.id} — `{job.stage}` output",
                    header=f"**Dir:** `{job.work_dir}`",
                    output=output,
                    color=discord.Color.green(),
                    filename=f"job-{job.id}-{job.stage}.md",
                )
                t_media, t_first_img = collect_evidence_files(
                    media_paths, work_path, max_files=9 if t_att is not None else 10
                )
                if len(t_media) == 1 and t_first_img:
                    t_embed.set_image(url=f"attachment://{t_first_img}")
                t_files: list[discord.File] = ([t_att] if t_att is not None else []) + t_media
                t_kwargs: dict[str, object] = {
                    "embed": t_embed,
                    "silent": SILENT_THREAD_UPDATES,
                }
                if t_files:
                    t_kwargs["files"] = t_files
                await thread.send(**t_kwargs)  # type: ignore[arg-type]

            if isinstance(approvals, discord.abc.Messageable):
                embed, attachment = build_output_payload(
                    title=f"Job #{job.id} finished stage `{job.stage}`",
                    header=(
                        f"**Idea:** {_clip_inline(job.idea, 240)}\n"
                        f"**Dir:** `{job.work_dir}`"
                    ),
                    output=output,
                    color=discord.Color.orange(),
                    filename=f"job-{job.id}-{job.stage}.md",
                )
                a_media, a_first_img = collect_evidence_files(
                    media_paths, work_path, max_files=9 if attachment is not None else 10
                )
                if len(a_media) == 1 and a_first_img:
                    embed.set_image(url=f"attachment://{a_first_img}")
                a_files: list[discord.File] = (
                    ([attachment] if attachment is not None else []) + a_media
                )
                decision_options = extract_decision_options(output)
                send_kwargs: dict[str, object] = {
                    "embed": embed,
                    "view": ApprovalView(self, job.id, options=decision_options),
                }
                if a_files:
                    send_kwargs["files"] = a_files
                await approvals.send(**send_kwargs)  # type: ignore[arg-type]
        finally:
            self._active_tasks.pop(job.id, None)
            self._active_work_dirs.pop(job.id, None)
            self._schedule_dispatch()

    @tasks.loop(minutes=60)
    async def scan_for_proposals(self) -> None:
        # Never burn requests immediately on startup; wait for the configured interval.
        if self.scan_for_proposals.current_loop == 0:
            return
        if self._queue_paused or self._is_in_quota_backoff():
            return
        await self._run_proposal_scan()

    def _select_scan_targets(
        self,
        target_project: str | None = None,
        force: bool = False,
    ) -> tuple[list[tuple[Path, str]], int]:
        """Return [(project_dir, fingerprint), ...] eligible for scanning and skipped count."""
        if not PROJECTS_ROOT.exists():
            return [], 0

        if target_project:
            candidate = self._resolve_existing_project_dir(target_project)
            if candidate is None:
                return [], 0
            return [(candidate, compute_project_fingerprint(candidate))], 0

        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=PROPOSAL_COOLDOWN_HOURS)
        growth_cutoff = now - timedelta(hours=PROPOSAL_GROWTH_COOLDOWN_HOURS)
        eligible: list[tuple[Path, str]] = []
        skipped = 0

        for project_dir in sorted(PROJECTS_ROOT.iterdir()):
            if not project_dir.is_dir() or project_dir.name.startswith("."):
                continue
            if project_dir.resolve() == ANVIL_DIR:
                skipped += 1
                continue
            if not force and self.db.has_pending_proposal(str(project_dir)):
                skipped += 1
                continue

            fingerprint = compute_project_fingerprint(project_dir)
            if not force:
                prev = self.db.get_project_scan(str(project_dir))
                if prev is not None:
                    prev_fp, prev_ts = prev
                    try:
                        prev_dt = datetime.fromisoformat(prev_ts)
                    except ValueError:
                        prev_dt = None
                    if prev_fp and prev_fp == fingerprint:
                        # Unchanged repos still get periodic product/growth ideation after growth_cutoff
                        if prev_dt is None or prev_dt > growth_cutoff:
                            skipped += 1
                            continue
                    elif prev_dt is not None and prev_dt > cutoff:
                        skipped += 1
                        continue

            eligible.append((project_dir, fingerprint))
            if len(eligible) >= PROPOSAL_MAX_PER_SCAN:
                break

        return eligible, skipped

    async def _run_proposal_scan(
        self,
        target_project: str | None = None,
        force: bool = False,
        deep: bool = False,
    ) -> str:
        if self._scan_lock.locked():
            return "Proposal scan already running."
        if not PROJECTS_ROOT.exists():
            return f"Projects root `{PROJECTS_ROOT}` does not exist."
        if self._is_in_quota_backoff():
            return "Skipped proposal scan: quota backoff active."

        proposals_channel = self.get_channel(PROPOSALS_CHANNEL_ID)
        if not isinstance(proposals_channel, discord.abc.Messageable):
            return "Proposals channel unavailable."

        async with self._scan_lock:
            targets, skipped = self._select_scan_targets(
                target_project=target_project, force=force
            )
            if not targets:
                if target_project:
                    return f"Project `{target_project}` not found in `{PROJECTS_ROOT}`."
                return f"No projects eligible for scanning (skipped {skipped})."

            scanned = 0
            created = 0
            for project_dir, fingerprint in targets:
                scanned += 1
                recent_titles = self.db.recent_proposal_titles(str(project_dir))
                result = await scan_project_for_proposal(
                    project_dir,
                    recent_titles=recent_titles,
                    deep=deep,
                )
                if result.quota_exhausted:
                    until = self._activate_quota_backoff()
                    await proposals_channel.send(
                        f"Stopped proposal scan after quota/rate-limit error on `{project_dir.name}`. "
                        f"Backoff active until `{until.isoformat()}`."
                    )
                    return (
                        f"Aborted on `{project_dir.name}` due to quota/rate limit "
                        f"(scanned={scanned}, created={created})."
                    )
                if result.error:
                    continue

                self.db.record_project_scan(str(project_dir), fingerprint)
                finding = result.proposal
                if not finding:
                    continue

                raw_evidence = finding.get("evidence_paths")
                evidence_list = (
                    [str(p) for p in raw_evidence if isinstance(p, str)]
                    if isinstance(raw_evidence, list)
                    else []
                )
                category = str(finding.get("category") or "improvement")
                prop = self.db.create_proposal(
                    project_dir=str(project_dir),
                    title=str(finding["title"]),
                    rationale=str(finding["rationale"]),
                    proposed_change=str(finding["proposed_change"]),
                    category=category,
                    evidence_paths=evidence_list,
                )
                created += 1
                badge_label, badge_color = format_proposal_badge(prop.category)
                embed, attachment = build_output_payload(
                    title=f"Proposal #{prop.id} [{badge_label}] — {prop.title}",
                    header=(
                        f"**Category:** **[{badge_label}]** · **Project:** `{project_dir.name}`\n"
                        f"**Why:** {prop.rationale}"
                    ),
                    output=prop.proposed_change,
                    color=badge_color,
                    filename=f"proposal-{prop.id}.md",
                )
                evidence_files, first_image = collect_proposal_evidence_files(
                    prop.evidence_paths, project_dir
                )
                if first_image:
                    embed.set_image(url=f"attachment://{first_image}")
                all_files = ([attachment] if attachment is not None else []) + evidence_files
                send_kwargs: dict[str, object] = {
                    "embed": embed,
                    "view": ProposalView(self, prop.id),
                }
                if len(all_files) == 1:
                    send_kwargs["file"] = all_files[0]
                elif len(all_files) > 1:
                    send_kwargs["files"] = all_files
                await proposals_channel.send(**send_kwargs)  # type: ignore[arg-type]

            return f"Scan complete: scanned={scanned}, skipped={skipped}, proposals_created={created}."

    @process_queue.before_loop
    async def before_process_queue(self) -> None:
        await self.wait_until_ready()

    @scan_for_proposals.before_loop
    async def before_scan_for_proposals(self) -> None:
        await self.wait_until_ready()


if __name__ == "__main__":
    AnvilBot().run(TOKEN)
