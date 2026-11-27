"""Anvil Discord bot: #ideas queue, #work-log stream, #approvals gate, and #proposals gate."""

from __future__ import annotations

import asyncio
import os
import re
import signal
from pathlib import Path

import discord
from discord.ext import tasks
from dotenv import load_dotenv

from db import QueueDB
from runner import run_stage, scan_project_for_proposal

load_dotenv()

TOKEN = os.environ["DISCORD_BOT_TOKEN"]
IDEAS_CHANNEL_ID = int(os.environ["IDEAS_CHANNEL_ID"])
WORK_LOG_CHANNEL_ID = int(os.environ["WORK_LOG_CHANNEL_ID"])
APPROVALS_CHANNEL_ID = int(os.environ["APPROVALS_CHANNEL_ID"])
PROPOSALS_CHANNEL_ID = int(os.environ["PROPOSALS_CHANNEL_ID"])
OWNER_USER_ID = int(os.environ["OWNER_USER_ID"]) if os.environ.get("OWNER_USER_ID") else None
PROJECTS_ROOT = Path(
    os.environ.get("PROJECTS_ROOT", "/home/strider/projects/anvil-projects")
)
PROPOSAL_SCAN_MINUTES = int(os.environ.get("PROPOSAL_SCAN_MINUTES", "60"))
DB_PATH = Path(__file__).parent / "queue.db"


def _slugify(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words[:5]) or "idea"


def _clip(text: str, limit: int = 1800) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 20] + "\n... (truncated)"


class ApprovalView(discord.ui.View):
    """Approve/Reject buttons in #approvals for completed job stages."""

    def __init__(self, db: QueueDB, job_id: int) -> None:
        super().__init__(timeout=None)
        self.db = db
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


class ProposalView(discord.ui.View):
    """Approve/Reject buttons in #proposals for autonomous improvement suggestions."""

    def __init__(self, db: QueueDB, proposal_id: int) -> None:
        super().__init__(timeout=None)
        self.db = db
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
            loop.add_signal_handler(sig, lambda s=sig: asyncio.create_task(self.graceful_shutdown(s)))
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

        idea = message.content.strip()
        if not idea:
            return

        work_dir = PROJECTS_ROOT / _slugify(idea)
        job = self.db.enqueue(idea=idea, work_dir=str(work_dir))
        await message.reply(
            f"Queued job **#{job.id}** at stage `{job.stage}` (`{work_dir}`)."
        )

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

            ok, output = await run_stage(job)
            if not ok:
                self.db.mark_failed(job.id, output)
                if isinstance(work_log, discord.abc.Messageable):
                    await work_log.send(
                        f"Job **#{job.id}** (`{job.stage}`) failed:\n```\n{_clip(output)}\n```"
                    )
                return

            self.db.mark_awaiting_approval(job.id, output)
            if isinstance(approvals, discord.abc.Messageable):
                await approvals.send(
                    content=(
                        f"**Job #{job.id}** finished stage `{job.stage}`.\n"
                        f"Idea: {job.idea}\n"
                        f"Dir: `{job.work_dir}`\n\n"
                        f"```\n{_clip(output, 1400)}\n```"
                    ),
                    view=ApprovalView(self.db, job.id),
                )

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
                await proposals_channel.send(
                    content=(
                        f"**Proposal #{prop.id}** for `{project_dir.name}`\n"
                        f"**{prop.title}**\n"
                        f"Why: {prop.rationale}\n"
                        f"Change: {_clip(prop.proposed_change, 1000)}"
                    ),
                    view=ProposalView(self.db, prop.id),
                )

    @process_queue.before_loop
    async def before_process_queue(self) -> None:
        await self.wait_until_ready()

    @scan_for_proposals.before_loop
    async def before_scan_for_proposals(self) -> None:
        await self.wait_until_ready()


if __name__ == "__main__":
    AnvilBot().run(TOKEN)
