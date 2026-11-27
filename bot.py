"""Anvil Discord bot: #ideas queue, #work-log stream, #progress tracker, #approvals, and #proposals."""

from __future__ import annotations

import asyncio
import io
import os
import re
import signal
from pathlib import Path

import discord
from discord.ext import tasks
from dotenv import load_dotenv

from db import PIPELINES, STAGES, Job, QueueDB
from runner import resolve_projects_root, run_stage, scan_project_for_proposal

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
PROPOSAL_SCAN_MINUTES = int(os.environ.get("PROPOSAL_SCAN_MINUTES", "60"))
DB_PATH = Path(__file__).parent / "queue.db"

EMBED_DESC_LIMIT = 3900


IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def is_image_attachment(att: discord.Attachment) -> bool:
    if att.content_type and att.content_type.startswith("image/"):
        return True
    return att.filename.lower().endswith(IMAGE_EXTENSIONS)


def _slugify(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words[:5]) or "idea"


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


def parse_idea_message(
    raw_text: str,
    projects_root: Path,
) -> tuple[str, str, Path | None]:
    """Return (pipeline, cleaned_task, existing_project_dir_or_none)."""
    text = raw_text.strip()
    pipeline = "feature"

    lowered = text.lower()
    if lowered.startswith("!product "):
        pipeline = "product"
        text = text[len("!product ") :].strip()
    elif text.startswith("$ "):
        pipeline = "product"
        text = text[2:].strip()

    target_dir: Path | None = None
    if ":" in text:
        prefix, rest = text.split(":", 1)
        candidate_name = prefix.strip()
        if candidate_name and "/" not in candidate_name and "\\" not in candidate_name:
            candidate = projects_root / candidate_name
            if candidate.is_dir():
                target_dir = candidate
                text = rest.strip() or text

    return pipeline, text, target_dir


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

    lines: list[str] = [
        f"**Task:** {_clip_inline(job.idea, 240)}",
        f"**Mode:** `{job.pipeline}` · **Dir:** `{job.work_dir}`",
        f"**Progress:** `[{bar}]` {filled}/{len(stages)} · `{job.stage}` · **{job.status}**",
    ]
    if elapsed_s is not None:
        lines.append(f"**Elapsed:** {_format_elapsed(elapsed_s)}")

    stage_lines: list[str] = []
    for i, stage_name in enumerate(stages):
        if job.status == "done" or i < idx:
            mark = "✅"
        elif i == idx and job.status == "running":
            mark = "🔨"
        elif i == idx and job.status == "awaiting_approval":
            mark = "⏸️"
        elif i == idx and job.status in ("failed", "rejected"):
            mark = "❌"
        else:
            mark = "⬜"
        stage_lines.append(f"{mark} `{stage_name}`")
    lines.append("\n".join(stage_lines))

    if note:
        lines.append(f"**Latest:** {_clip_inline(note, 280)}")

    color_map = {
        "done": discord.Color.green(),
        "running": discord.Color.gold(),
        "awaiting_approval": discord.Color.orange(),
        "failed": discord.Color.red(),
        "rejected": discord.Color.red(),
    }
    return discord.Embed(
        title=f"Job #{job.id} Progress",
        description="\n\n".join(lines),
        color=color_map.get(job.status, discord.Color.blurple()),
    )


def build_output_payload(
    title: str,
    header: str,
    output: str,
    color: discord.Color,
    filename: str = "stage-output.md",
) -> tuple[discord.Embed, discord.File | None]:
    """Render output as native Discord Markdown in an Embed, attaching full .md if longer."""
    body = output.strip() or "(no output)"
    budget = EMBED_DESC_LIMIT - len(header) - 60
    attachment: discord.File | None = None

    if len(body) <= budget:
        desc = f"{header}\n\n{body}"
    else:
        cut = body.rfind("\n", 0, max(200, budget))
        if cut < 200:
            cut = budget
        excerpt = body[:cut].rstrip()
        desc = (
            f"{header}\n\n{excerpt}\n\n"
            f"*Output exceeded {EMBED_DESC_LIMIT} chars — full text attached as `{filename}`.*"
        )
        attachment = discord.File(io.BytesIO(body.encode("utf-8")), filename=filename)

    return discord.Embed(title=title, description=desc, color=color), attachment


class ApprovalView(discord.ui.View):
    """Approve/Reject buttons in #approvals for completed job stages."""

    def __init__(self, bot: AnvilBot, job_id: int) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.db = bot.db
        self.job_id = job_id

    def _is_authorized(self, interaction: discord.Interaction) -> bool:
        return OWNER_USER_ID is None or interaction.user.id == OWNER_USER_ID

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.green)
    async def approve_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can approve.", ephemeral=True)
            return

        updated = self.db.approve(self.job_id)
        if not updated:
            await interaction.response.send_message(
                f"Job #{self.job_id} is no longer awaiting approval.", ephemeral=True
            )
            return

        for child in self.children:
            child.disabled = True  # type: ignore[attr-defined]

        status_line = (
            f"Approved by {interaction.user.mention}. Job #{updated.id} is finished (`done`)."
            if updated.status == "done"
            else f"Approved by {interaction.user.mention}. Queued stage `{updated.stage}`."
        )
        await interaction.response.edit_message(content=status_line, view=self)
        await self.bot.sync_progress(updated)

    @discord.ui.button(label="Reject", style=discord.ButtonStyle.red)
    async def reject_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can reject.", ephemeral=True)
            return

        updated = self.db.reject(self.job_id, f"Rejected by {interaction.user.name}")
        if not updated:
            await interaction.response.send_message(
                f"Job #{self.job_id} is no longer awaiting approval.", ephemeral=True
            )
            return

        for child in self.children:
            child.disabled = True  # type: ignore[attr-defined]

        await interaction.response.edit_message(
            content=f"Rejected by {interaction.user.mention}. Job #{updated.id} stopped.",
            view=self,
        )
        await self.bot.sync_progress(updated, note=f"Rejected by {interaction.user.name}")


class ProposalView(discord.ui.View):
    """Approve/Reject buttons in #proposals for autonomous improvement suggestions."""

    def __init__(self, bot: AnvilBot, proposal_id: int) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.db = bot.db
        self.proposal_id = proposal_id

    def _is_authorized(self, interaction: discord.Interaction) -> bool:
        return OWNER_USER_ID is None or interaction.user.id == OWNER_USER_ID

    @discord.ui.button(label="Approve Proposal", style=discord.ButtonStyle.green)
    async def approve_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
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
        for child in self.children:
            child.disabled = True  # type: ignore[attr-defined]

        await interaction.response.edit_message(
            content=(
                f"Approved proposal **#{prop.id}** ({prop.title}). "
                f"Queued as Job **#{job.id}** (`{job.stage}`)."
            ),
            view=self,
        )
        await self.bot.sync_progress(job)

    @discord.ui.button(label="Reject Proposal", style=discord.ButtonStyle.red)
    async def reject_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message("Only the owner can reject.", ephemeral=True)
            return

        prop = self.db.reject_proposal(self.proposal_id)
        if not prop:
            await interaction.response.send_message(
                f"Proposal #{self.proposal_id} is no longer pending.", ephemeral=True
            )
            return

        for child in self.children:
            child.disabled = True  # type: ignore[attr-defined]

        await interaction.response.edit_message(
            content=f"Rejected proposal **#{prop.id}** ({prop.title}).",
            view=self,
        )


class AnvilBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.db = QueueDB(DB_PATH)
        self._worker_lock = asyncio.Lock()
        self._scan_lock = asyncio.Lock()
        self._announced_online = False
        self._shutting_down = False

    async def setup_hook(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(
                sig, lambda s=sig: asyncio.create_task(self.graceful_shutdown(s))
            )
        self.process_queue.start()
        self.scan_for_proposals.change_interval(minutes=PROPOSAL_SCAN_MINUTES)
        self.scan_for_proposals.start()

    async def on_ready(self) -> None:
        print(f"Anvil connected as {self.user}")
        if not self._announced_online:
            self._announced_online = True
            work_log = self.get_channel(WORK_LOG_CHANNEL_ID)
            if isinstance(work_log, discord.abc.Messageable):
                await work_log.send("Anvil is online and ready for action.")

    async def graceful_shutdown(self, sig: signal.Signals) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        print(f"Received {sig.name}, shutting down...")
        self.process_queue.cancel()
        self.scan_for_proposals.cancel()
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

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if OWNER_USER_ID is not None and message.author.id != OWNER_USER_ID:
            return

        if message.channel.id == PROPOSALS_CHANNEL_ID and message.content.strip() == "!scan":
            await message.reply("Scanning projects for proposals...")
            await self._run_proposal_scan()
            return

        if message.channel.id != IDEAS_CHANNEL_ID:
            return

        raw_idea = message.content.strip()
        image_attachments = [att for att in message.attachments if is_image_attachment(att)]
        if not raw_idea and not image_attachments:
            return

        pipeline, idea, existing_dir = parse_idea_message(raw_idea, PROJECTS_ROOT)
        slug_source = idea or image_attachments[0].filename
        work_dir = existing_dir if existing_dir is not None else PROJECTS_ROOT / _slugify(slug_source)

        saved_paths: list[Path] = []
        if image_attachments:
            att_dir = work_dir / ".anvil-attachments"
            att_dir.mkdir(parents=True, exist_ok=True)
            for idx, att in enumerate(image_attachments, start=1):
                safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", att.filename) or f"image-{idx}.png"
                dest = att_dir / f"{message.id}-{idx}-{safe_name}"
                await att.save(dest)
                saved_paths.append(dest)

        full_idea = idea or "Analyze the attached image(s) and propose next steps."
        if saved_paths:
            refs = "\n".join(f"- {p}" for p in saved_paths)
            full_idea = f"{full_idea}\n\nAttached images (inspect these files):\n{refs}"

        job = self.db.enqueue(idea=full_idea, work_dir=str(work_dir), pipeline=pipeline)
        img_note = f" with {len(saved_paths)} image(s)" if saved_paths else ""
        await message.reply(
            f"Queued job **#{job.id}** (`{job.pipeline}`){img_note} at stage `{job.stage}` (`{work_dir}`)."
        )
        await self.sync_progress(job)

    @tasks.loop(seconds=5)
    async def process_queue(self) -> None:
        if self._worker_lock.locked():
            return

        async with self._worker_lock:
            job = self.db.claim_next_queued()
            if not job:
                return

            work_log = self.get_channel(WORK_LOG_CHANNEL_ID)
            approvals = self.get_channel(APPROVALS_CHANNEL_ID)

            if isinstance(work_log, discord.abc.Messageable):
                await work_log.send(
                    f"Started job **#{job.id}** (`{job.stage}`): {job.idea}"
                )
            await self.sync_progress(job, elapsed_s=0.0, note="Starting...")

            async def _on_progress(elapsed_s: float, latest_line: str) -> None:
                fresh = self.db.get(job.id) or job
                await self.sync_progress(fresh, elapsed_s=elapsed_s, note=latest_line)

            ok, output = await run_stage(job, on_progress=_on_progress)
            if not ok:
                self.db.mark_failed(job.id, output)
                failed_job = self.db.get(job.id) or job
                await self.sync_progress(failed_job, note=output)
                if isinstance(work_log, discord.abc.Messageable):
                    embed, attachment = build_output_payload(
                        title=f"Job #{job.id} failed at {job.stage}",
                        header=f"**Idea:** {_clip_inline(job.idea, 240)}",
                        output=output,
                        color=discord.Color.red(),
                        filename=f"job-{job.id}-{job.stage}-error.md",
                    )
                    kwargs: dict[str, object] = {"embed": embed}
                    if attachment is not None:
                        kwargs["file"] = attachment
                    await work_log.send(**kwargs)  # type: ignore[arg-type]
                return

            self.db.mark_awaiting_approval(job.id, output)
            awaiting_job = self.db.get(job.id) or job
            await self.sync_progress(awaiting_job, note="Waiting for approval in #approvals.")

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
                send_kwargs: dict[str, object] = {
                    "embed": embed,
                    "view": ApprovalView(self, job.id),
                }
                if attachment is not None:
                    send_kwargs["file"] = attachment
                await approvals.send(**send_kwargs)  # type: ignore[arg-type]

    @tasks.loop(minutes=60)
    async def scan_for_proposals(self) -> None:
        await self._run_proposal_scan()

    async def _run_proposal_scan(self) -> None:
        if self._scan_lock.locked() or not PROJECTS_ROOT.exists():
            return

        proposals_channel = self.get_channel(PROPOSALS_CHANNEL_ID)
        if not isinstance(proposals_channel, discord.abc.Messageable):
            return

        async with self._scan_lock:
            for project_dir in sorted(PROJECTS_ROOT.iterdir()):
                if not project_dir.is_dir() or project_dir.name.startswith("."):
                    continue
                finding = await scan_project_for_proposal(project_dir)
                if not finding:
                    continue
                prop = self.db.create_proposal(
                    project_dir=str(project_dir),
                    title=str(finding["title"]),
                    rationale=str(finding["rationale"]),
                    proposed_change=str(finding["proposed_change"]),
                )
                embed, attachment = build_output_payload(
                    title=f"Proposal #{prop.id} — {prop.title}",
                    header=f"**Project:** `{project_dir.name}`\n**Why:** {prop.rationale}",
                    output=prop.proposed_change,
                    color=discord.Color.blurple(),
                    filename=f"proposal-{prop.id}.md",
                )
                send_kwargs: dict[str, object] = {
                    "embed": embed,
                    "view": ProposalView(self, prop.id),
                }
                if attachment is not None:
                    send_kwargs["file"] = attachment
                await proposals_channel.send(**send_kwargs)  # type: ignore[arg-type]

    @process_queue.before_loop
    async def before_process_queue(self) -> None:
        await self.wait_until_ready()

    @scan_for_proposals.before_loop
    async def before_scan_for_proposals(self) -> None:
        await self.wait_until_ready()


if __name__ == "__main__":
    AnvilBot().run(TOKEN)
