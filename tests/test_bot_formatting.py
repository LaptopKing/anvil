import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

try:
    import discord
except ModuleNotFoundError as exc:
    raise unittest.SkipTest("discord.py not installed (run with .venv/bin/python)") from exc

# Provide dummy env vars before importing bot module-level config
os.environ.setdefault("DISCORD_BOT_TOKEN", "test-token")
os.environ.setdefault("IDEAS_CHANNEL_ID", "1")
os.environ.setdefault("WORK_LOG_CHANNEL_ID", "2")
os.environ.setdefault("APPROVALS_CHANNEL_ID", "3")
os.environ.setdefault("PROPOSALS_CHANNEL_ID", "4")

import bot as bot_mod
from bot import (
    EMBED_DESC_LIMIT,
    AnvilBot,
    build_output_payload,
    format_progress_embed,
    is_image_attachment,
)
from db import Job, QueueDB
from runner import ProposalScanResult


class TestBotFormatting(unittest.TestCase):
    def _sample_job(self, stage: str = "build", status: str = "running") -> Job:
        return Job(
            id=7,
            idea="PlainTape companion app",
            stage=stage,
            status=status,
            work_dir="/home/strider/projects/plaintape",
            last_output="",
            created_at="2026-11-27T00:00:00+00:00",
            updated_at="2026-11-27T00:00:00+00:00",
            pipeline="product",
        )

    def test_progress_embed_shows_bar_and_stages(self) -> None:
        embed = format_progress_embed(self._sample_job("build", "running"), elapsed_s=75, note="Running tests")
        self.assertEqual(embed.title, "Job #7 Progress")
        assert embed.description is not None
        self.assertIn("`[■■□□]` 2/4", embed.description)
        self.assertIn("01m 15s", embed.description)
        self.assertIn("Running tests", embed.description)

    def test_output_payload_renders_markdown_without_code_fence(self) -> None:
        embed, attachment = build_output_payload(
            title="Job #7 finished",
            header="**Dir:** `/tmp/demo`",
            output="### Summary\n\n- **Price:** EUR 19/mo",
            color=discord.Color.orange(),
        )
        self.assertIsNone(attachment)
        assert embed.description is not None
        self.assertIn("### Summary", embed.description)
        self.assertNotIn("```", embed.description)

    def test_output_payload_attaches_markdown_file_when_long(self) -> None:
        long_text = "\n".join(f"- Line {i}: detail" for i in range(400))
        embed, attachment = build_output_payload(
            title="Long output",
            header="**Dir:** `/tmp/demo`",
            output=long_text,
            color=discord.Color.orange(),
            filename="full.md",
        )
        self.assertIsNotNone(attachment)
        assert attachment is not None
        self.assertEqual(attachment.filename, "full.md")
        assert embed.description is not None
        self.assertLessEqual(len(embed.description), 4096)
        self.assertIn("full.md", embed.description)

    def test_is_image_attachment(self) -> None:
        png = MagicMock(spec=discord.Attachment)
        png.content_type = "image/png"
        png.filename = "screen.png"
        self.assertTrue(is_image_attachment(png))

        webp_no_mime = MagicMock(spec=discord.Attachment)
        webp_no_mime.content_type = None
        webp_no_mime.filename = "mockup.WEBP"
        self.assertTrue(is_image_attachment(webp_no_mime))

        txt = MagicMock(spec=discord.Attachment)
        txt.content_type = "text/plain"
        txt.filename = "notes.txt"
        self.assertFalse(is_image_attachment(txt))

    def test_extract_and_collect_media_from_markdown_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "quadrel"
            logo_dir = project / "assets" / "logo"
            logo_dir.mkdir(parents=True)
            names = [f"quadrel-logo-{i}.png" for i in range(1, 6)]
            for name in names:
                (logo_dir / name).write_bytes(b"\x89PNG\r\n\x1a\n")

            output = "\n".join(
                f"{i}. [{name}](file://{(logo_dir / name).as_posix()})"
                for i, name in enumerate(names, start=1)
            )
            output += "\nIgnore remote: https://example.com/pic.png and outside: /etc/passwd.png"

            paths = bot_mod.extract_media_paths_from_output(output)
            self.assertNotIn("https://example.com/pic.png", paths)
            self.assertEqual(len(paths), 6)  # 5 valid + /etc/passwd.png (filtered below)

            files, first_img = bot_mod.collect_evidence_files(paths, project, max_files=10)
            try:
                self.assertEqual([f.filename for f in files], names)
                self.assertEqual(first_img, "quadrel-logo-1.png")
            finally:
                for f in files:
                    f.close()

    def test_extract_decision_options_parses_numbered_choices(self) -> None:
        output = (
            "## Options\n"
            "1. **Open Book + 4-Bar Chart (Book option):** [quadrel-logo-1-book.png](file:///a/1.png)\n"
            "2. **2x2 Interlocking Tiles:**\n"
            "3. **Isometric 3x3 Block Cube:**\n"
            "4. **Owl Reading a Notebook:**\n"
            "5. **Retro CRT Monitor + Chart:**\n"
        )
        opts = bot_mod.extract_decision_options(output)
        self.assertEqual(
            opts,
            [
                ("1", "Open Book + 4-Bar Chart (Book option)"),
                ("2", "2x2 Interlocking Tiles"),
                ("3", "Isometric 3x3 Block Cube"),
                ("4", "Owl Reading a Notebook"),
                ("5", "Retro CRT Monitor + Chart"),
            ],
        )
        self.assertEqual(bot_mod.extract_decision_options("## Options\n1. Only one item"), [])

    def test_extract_decision_options_ignores_report_lists_and_code_blocks(self) -> None:
        report_output = (
            "### Why the Previous Update Felt Too Similar & Crowded\n"
            "1. **Voiceover & backing track:** Legacy `1.10x` delivery felt hurried.\n"
            "2. **Visual clutter:** Every shot stacked a top badge and particles.\n\n"
            "### What Changed\n"
            "1. Lowered natural tone base speeds.\n"
            "2. Added clean diagram overlays.\n"
            "```markdown\n"
            "Option 1: Not a real option\n"
            "Option 2: Still inside code block\n"
            "```\n"
        )
        self.assertEqual(bot_mod.extract_decision_options(report_output), [])

    def test_extract_decision_options_supports_explicit_option_prefix_and_later_prompt(self) -> None:
        explicit_prefix = (
            "Option 1: Keep the current pacing\n"
            "Option 2: Slow down by 10%\n"
        )
        self.assertEqual(
            bot_mod.extract_decision_options(explicit_prefix),
            [("1", "Keep the current pacing"), ("2", "Slow down by 10%")],
        )

        mixed_output = (
            "### What Changed\n"
            "1. Updated voiceover\n"
            "2. Updated renderer\n\n"
            "### Which direction would you prefer?\n"
            "1. Deeper bass\n"
            "2. Faster pacing\n"
        )
        self.assertEqual(
            bot_mod.extract_decision_options(mixed_output),
            [("1", "Deeper bass"), ("2", "Faster pacing")],
        )


class TestApprovalViewOptions(unittest.IsolatedAsyncioTestCase):
    async def test_select_option_queues_followup_and_disables_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = QueueDB(Path(tmp) / "queue.db")
            job = db.enqueue("Make 5 logos", "/tmp/quadrel", pipeline="product", stage="iterate")
            claimed = db.claim_next_queued()
            assert claimed is not None
            db.mark_awaiting_approval(claimed.id, "## Options\n1. Option A\n2. Option B")

            bot = MagicMock()
            bot.db = db
            bot.sync_progress = AsyncMock()
            bot.get_channel = MagicMock(return_value=None)

            view = bot_mod.ApprovalView(
                bot,
                claimed.id,
                options=[("1", "Option A"), ("2", "Option B")],
            )
            selects = [c for c in view.children if isinstance(c, discord.ui.Select)]
            buttons = [c for c in view.children if isinstance(c, discord.ui.Button)]
            self.assertEqual(len(selects), 1)
            self.assertEqual([b.label for b in buttons], ["Approve", "Reject"])
            self.assertEqual(len(selects[0].options), 2)
            self.assertEqual(
                [o.value for o in selects[0].options],
                ["1. Option A", "2. Option B"],
            )

            interaction = MagicMock()
            interaction.user = MagicMock(id=bot_mod.OWNER_USER_ID or 1, mention="<@1>")
            interaction.user.name = "owner"
            interaction.response = MagicMock()
            interaction.response.edit_message = AsyncMock()
            interaction.response.send_message = AsyncMock()

            await view.handle_option_select(interaction, "2. Option B")

            updated = db.get(claimed.id)
            assert updated is not None
            self.assertEqual(updated.status, "queued")
            self.assertIn("Selected option: 2. Option B", updated.idea)
            self.assertTrue(all(c.disabled for c in view.children))
            interaction.response.edit_message.assert_awaited_once()
            bot.sync_progress.assert_awaited_once()

    async def test_reject_option_in_dropdown_and_buttons_when_no_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = QueueDB(Path(tmp) / "queue.db")
            j1 = db.enqueue("Pick one", "/tmp/quadrel", pipeline="feature", stage="build")
            c1 = db.claim_next_queued()
            assert c1 is not None
            db.mark_awaiting_approval(c1.id, "1. Option A\n2. Option B")

            bot = MagicMock()
            bot.db = db
            bot.sync_progress = AsyncMock()

            view_with_opts = bot_mod.ApprovalView(
                bot,
                c1.id,
                options=[("1", "Option A"), ("2", "Option B")],
            )
            interaction = MagicMock()
            interaction.user = MagicMock(id=bot_mod.OWNER_USER_ID or 1, mention="<@1>")
            interaction.user.name = "owner"
            interaction.response = MagicMock()
            interaction.response.edit_message = AsyncMock()
            interaction.response.send_message = AsyncMock()

            await view_with_opts.handle_option_select(interaction, bot_mod.REJECT_OPTION_VALUE)
            rejected = db.get(c1.id)
            assert rejected is not None
            self.assertEqual(rejected.status, "rejected")

            plain_view = bot_mod.ApprovalView(bot, c1.id, options=None)
            self.assertEqual(
                [c.label for c in plain_view.children if isinstance(c, discord.ui.Button)],
                ["Approve", "Reject"],
            )
            self.assertEqual(
                [c for c in plain_view.children if isinstance(c, discord.ui.Select)],
                [],
            )


class TestProposalScanSafety(unittest.IsolatedAsyncioTestCase):
    def test_auto_scan_disabled_by_default(self) -> None:
        self.assertFalse(bot_mod.ENABLE_AUTO_PROPOSAL_SCAN)
        self.assertEqual(bot_mod.PROPOSAL_SCAN_MINUTES, 0)

    def test_select_scan_targets_skips_unchanged_pending_and_caps_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("alpha", "beta", "gamma", "delta"):
                proj = root / name
                proj.mkdir()
                (proj / "main.py").write_text("print(1)\n", encoding="utf-8")

            db = QueueDB(root / "queue.db")
            db.create_proposal(str(root / "alpha"), "Existing", "Why", "Change")
            beta_fp = bot_mod.compute_project_fingerprint(root / "beta")
            db.record_project_scan(str(root / "beta"), beta_fp)

            anvil = AnvilBot.__new__(AnvilBot)
            anvil.db = db
            anvil._quota_backoff_until = None

            with patch.object(bot_mod, "PROJECTS_ROOT", root), patch.object(
                bot_mod, "PROPOSAL_MAX_PER_SCAN", 1
            ):
                targets, skipped = anvil._select_scan_targets()

            self.assertEqual(skipped, 2)  # alpha (pending proposal) + beta (unchanged)
            self.assertEqual(len(targets), 1)
            self.assertEqual(targets[0][0].name, "delta")

    async def test_run_proposal_scan_aborts_immediately_on_quota_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("alpha", "beta"):
                proj = root / name
                proj.mkdir()
                (proj / "main.py").write_text("print(1)\n", encoding="utf-8")

            db = QueueDB(root / "queue.db")
            anvil = AnvilBot.__new__(AnvilBot)
            anvil.db = db
            anvil._scan_lock = bot_mod.asyncio.Lock()
            anvil._quota_backoff_until = None
            fake_channel = MagicMock(spec=discord.TextChannel)
            fake_channel.send = AsyncMock()
            anvil.get_channel = MagicMock(return_value=fake_channel)  # type: ignore[method-assign]

            scan_mock = AsyncMock(
                return_value=ProposalScanResult(
                    error="RESOURCE_EXHAUSTED (code 429)", quota_exhausted=True
                )
            )
            with patch.object(bot_mod, "PROJECTS_ROOT", root), patch.object(
                bot_mod, "scan_project_for_proposal", scan_mock
            ):
                summary = await anvil._run_proposal_scan()

            self.assertEqual(scan_mock.await_count, 1)
            self.assertIn("quota/rate limit", summary)
            self.assertTrue(anvil._is_in_quota_backoff())

    def test_collect_proposal_evidence_files_filters_paths_and_sets_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "webapp"
            ev_dir = proj / ".anvil-proposals"
            ev_dir.mkdir(parents=True)
            img = ev_dir / "layout-bug.png"
            vid = ev_dir / "repro.webm"
            txt = ev_dir / "notes.txt"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            vid.write_bytes(b"\x1a\x45\xdf\xa3")
            txt.write_text("not media", encoding="utf-8")

            files, first_img = bot_mod.collect_proposal_evidence_files(
                [
                    ".anvil-proposals/layout-bug.png",
                    str(vid),
                    str(txt),
                    "/etc/passwd",
                ],
                proj,
            )
            self.assertEqual(len(files), 2)
            self.assertEqual([f.filename for f in files], ["layout-bug.png", "repro.webm"])
            self.assertEqual(first_img, "layout-bug.png")

    def test_format_proposal_badge_colors_and_labels(self) -> None:
        label, color = bot_mod.format_proposal_badge("ui_ux")
        self.assertEqual(label, "UI/UX")
        self.assertEqual(color, discord.Color.magenta())

        bug_label, bug_color = bot_mod.format_proposal_badge("bug")
        self.assertEqual(bug_label, "BUG")
        self.assertEqual(bug_color, discord.Color.red())

    def test_format_git_report_embed_lists_created_and_modified(self) -> None:
        job = Job(
            id=11,
            idea="Simplify RSS form",
            stage="iterate",
            status="done",
            work_dir="/tmp/getmynews",
            last_output="ok",
            created_at="2026-11-28T00:00:00+00:00",
            updated_at="2026-11-28T00:00:00+00:00",
        )
        embed = bot_mod.format_git_report_embed(
            job,
            {
                "branch": "main",
                "created": ["src/new.ts"],
                "modified": ["src/app.ts"],
                "deleted": [],
                "diff_stat": " src/app.ts | 4 ++--",
            },
        )
        assert embed.title is not None and embed.description is not None
        self.assertIn("**[GIT COMMIT]**", embed.title)
        self.assertIn("Created (1)", embed.description)
        self.assertIn("`src/new.ts`", embed.description)
        self.assertIn("Modified (1)", embed.description)


class TestProjectRouteView(unittest.IsolatedAsyncioTestCase):
    async def test_pick_existing_moves_staged_attachments_and_queues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = root / "notex"
            existing.mkdir()
            inbox = root / ".anvil-inbox" / "999"
            inbox.mkdir(parents=True)
            staged_img = inbox / "999-1-screen.png"
            staged_img.write_bytes(b"\x89PNG\r\n\x1a\n")

            db = QueueDB(root / "queue.db")
            job = db.enqueue(
                idea=f"Fix sidebar\n\nAttached images (inspect these files):\n- {staged_img}",
                work_dir="",
                pipeline="feature",
                status="awaiting_project",
            )

            bot = MagicMock()
            bot.db = db
            bot.sync_progress = AsyncMock()
            bot._finalize_project_assignment = (
                lambda jid, cdir, is_new=False: AnvilBot._finalize_project_assignment(
                    bot, jid, cdir, is_new=is_new
                )
            )

            view = bot_mod.ProjectRouteView(bot, job.id, ["notex"], suggested_slug="fix-sidebar")
            interaction = MagicMock()
            interaction.user = MagicMock()
            interaction.user.id = 1
            interaction.user.mention = "@owner"
            interaction.response = MagicMock()
            interaction.response.edit_message = AsyncMock()
            interaction.response.send_message = AsyncMock()

            with patch.object(bot_mod, "PROJECTS_ROOT", root), patch.object(
                bot_mod, "OWNER_USER_ID", None
            ):
                await view.handle_pick_existing(interaction, "notex")

            updated = db.get(job.id)
            assert updated is not None
            self.assertEqual(updated.status, "queued")
            self.assertEqual(updated.work_dir, str(existing))
            moved = existing / ".anvil-attachments" / "999-1-screen.png"
            self.assertTrue(moved.is_file())
            self.assertIn(str(moved), updated.idea)
            self.assertNotIn(str(staged_img), updated.idea)
            bot.sync_progress.assert_awaited_once()

    async def test_create_new_and_cancel_buttons(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = QueueDB(root / "queue.db")
            j1 = db.enqueue(idea="Brand new tool", work_dir="", status="awaiting_project")
            j2 = db.enqueue(idea="Nevermind", work_dir="", status="awaiting_project")

            bot = MagicMock()
            bot.db = db
            bot.sync_progress = AsyncMock()
            bot._finalize_project_assignment = (
                lambda jid, cdir, is_new=False: AnvilBot._finalize_project_assignment(
                    bot, jid, cdir, is_new=is_new
                )
            )

            interaction = MagicMock()
            interaction.user = MagicMock()
            interaction.user.id = 1
            interaction.user.mention = "@owner"
            interaction.response = MagicMock()
            interaction.response.edit_message = AsyncMock()
            interaction.response.send_message = AsyncMock()

            view1 = bot_mod.ProjectRouteView(bot, j1.id, [], suggested_slug="brand-new-tool")
            view2 = bot_mod.ProjectRouteView(bot, j2.id, [], suggested_slug="nevermind")

            with patch.object(bot_mod, "PROJECTS_ROOT", root), patch.object(
                bot_mod, "OWNER_USER_ID", None
            ):
                await view1._on_create_new(interaction)
                await view2._on_cancel(interaction)

            u1 = db.get(j1.id)
            u2 = db.get(j2.id)
            assert u1 is not None and u2 is not None
            self.assertEqual(u1.status, "queued")
            self.assertTrue((root / "brand-new-tool").is_dir())
            self.assertEqual(u2.status, "rejected")


class TestPersistentInteractions(unittest.IsolatedAsyncioTestCase):
    async def test_on_interaction_routes_approve_and_options_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = QueueDB(root / "queue.db")
            j1 = db.enqueue("Fix bug", "/tmp/notex", pipeline="feature", stage="build")
            c1 = db.claim_next_queued()
            assert c1 is not None
            db.mark_awaiting_approval(c1.id, "All tests pass")

            j2 = db.enqueue("Pick style", "/tmp/notex", pipeline="feature", stage="build")
            c2 = db.claim_next_queued()
            assert c2 is not None
            db.mark_awaiting_approval(c2.id, "1. Minimal\n2. Editorial")

            bot = MagicMock(spec=AnvilBot)
            bot.db = db
            bot.sync_progress = AsyncMock()
            bot.offer_git_commit = AsyncMock()
            bot.get_channel = MagicMock(return_value=None)

            def _make_interaction(custom_id: str, values: list[str] | None = None) -> MagicMock:
                inter = MagicMock()
                inter.type = discord.InteractionType.component
                inter.data = {"custom_id": custom_id}
                if values is not None:
                    inter.data["values"] = values
                inter.message = None
                inter.user = MagicMock(id=bot_mod.OWNER_USER_ID or 1, mention="<@1>")
                inter.user.name = "owner"
                inter.response = MagicMock()
                inter.response.edit_message = AsyncMock()
                inter.response.send_message = AsyncMock()
                return inter

            with patch.object(bot_mod, "OWNER_USER_ID", None):
                await AnvilBot.on_interaction(bot, _make_interaction(f"anvil:approve:{c1.id}"))
                await AnvilBot.on_interaction(
                    bot, _make_interaction(f"anvil:opt:{c2.id}", values=["2. Editorial"])
                )

            u1 = db.get(c1.id)
            u2 = db.get(c2.id)
            assert u1 is not None and u2 is not None
            self.assertEqual(u1.stage, "iterate")
            self.assertEqual(u1.status, "queued")
            self.assertEqual(u2.status, "queued")
            self.assertIn("Selected option: 2. Editorial", u2.idea)


class TestConcurrentQueueDispatch(unittest.IsolatedAsyncioTestCase):
    async def test_dispatches_up_to_three_concurrent_jobs_and_starts_next_immediately(self) -> None:
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            db = QueueDB(Path(tmp) / "queue.db")
            j1 = db.enqueue("Task 1", "/tmp/p1")
            j2 = db.enqueue("Task 2", "/tmp/p2")
            j3 = db.enqueue("Task 3", "/tmp/p3")
            j4 = db.enqueue("Task 4", "/tmp/p4")

            bot = MagicMock(spec=AnvilBot)
            bot.db = db
            bot._queue_paused = False
            bot._shutting_down = False
            bot._is_in_quota_backoff = MagicMock(return_value=False)
            bot._dispatch_lock = asyncio.Lock()
            bot._active_tasks = {}
            bot._active_work_dirs = {}
            bot._schedule_dispatch = lambda: AnvilBot._schedule_dispatch(bot)
            bot._dispatch_queue = lambda: AnvilBot._dispatch_queue(bot)

            started: list[int] = []
            release_first = asyncio.Event()

            async def fake_run(job: Job) -> None:
                try:
                    started.append(job.id)
                    if job.id == j1.id:
                        await release_first.wait()
                    else:
                        await asyncio.sleep(0.02)
                finally:
                    bot._active_tasks.pop(job.id, None)
                    bot._active_work_dirs.pop(job.id, None)
                    bot._schedule_dispatch()

            bot._run_claimed_job = fake_run

            await AnvilBot._dispatch_queue(bot)
            await asyncio.sleep(0.01)
            self.assertEqual(sorted(started), [j1.id, j2.id, j3.id])
            self.assertEqual(len(bot._active_tasks), 3)

            release_first.set()
            await asyncio.sleep(0.05)
            self.assertEqual(sorted(started), [j1.id, j2.id, j3.id, j4.id])


class TestSelfHealingRunner(unittest.IsolatedAsyncioTestCase):
    async def test_self_heals_on_timeout_and_skips_retry_on_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "quadrel"
            proj.mkdir()
            db = QueueDB(root / "queue.db")

            j1 = db.enqueue("Render compare video", str(proj), pipeline="feature", stage="iterate")
            c1 = db.claim_next_queued()
            assert c1 is not None

            bot = MagicMock(spec=AnvilBot)
            bot.db = db
            bot.sync_progress = AsyncMock()
            bot.get_channel = MagicMock(return_value=None)
            bot._active_tasks = {}
            bot._active_work_dirs = {}
            bot._schedule_dispatch = MagicMock()

            calls: list[str] = []

            async def fake_run_stage(job: Job, on_progress=None, recovery_note: str = ""):
                calls.append(recovery_note)
                if len(calls) == 1:
                    return False, 'AGY_ERROR: {"reason":"print_timeout"}', "conv-1"
                return True, "Fixed ffmpeg command and rendered video.", "conv-1"

            with patch.object(bot_mod, "run_stage", side_effect=fake_run_stage):
                await AnvilBot._run_claimed_job(bot, c1)

            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], "")
            self.assertIn("print_timeout", calls[1])
            healed = db.get(c1.id)
            assert healed is not None
            self.assertEqual(healed.status, "awaiting_approval")

            j2 = db.enqueue("Quota test", str(proj), pipeline="feature", stage="iterate")
            c2 = db.claim_next_queued()
            assert c2 is not None
            quota_calls = 0

            async def fake_quota_stage(job: Job, on_progress=None, recovery_note: str = ""):
                nonlocal quota_calls
                quota_calls += 1
                return False, "429 RESOURCE_EXHAUSTED", ""

            bot._queue_paused = False
            bot._activate_quota_backoff = MagicMock(
                return_value=bot_mod.datetime(2099, 1, 1, tzinfo=bot_mod.timezone.utc)
            )
            with patch.object(bot_mod, "run_stage", side_effect=fake_quota_stage):
                await AnvilBot._run_claimed_job(bot, c2)

            self.assertEqual(quota_calls, 1)
            bot._activate_quota_backoff.assert_called_once()
            self.assertFalse(bot._queue_paused)
            c2_after = db.get(c2.id)
            assert c2_after is not None
            self.assertEqual(c2_after.status, "queued")

    async def test_persisted_quota_backoff_and_safe_restart_requeues_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = QueueDB(Path(tmp) / "queue.db")
            j_run = db.enqueue("In-flight job", tmp, pipeline="feature", stage="build")
            claimed = db.claim_next_queued()
            assert claimed is not None

            bot = MagicMock(spec=AnvilBot)
            bot.db = db
            bot._shutting_down = False
            bot._quota_backoff_until = None
            bot._active_tasks = {}
            bot.process_queue = MagicMock()
            bot.scan_for_proposals = MagicMock()
            bot.sync_progress = AsyncMock()
            bot.get_channel = MagicMock(return_value=None)

            until = AnvilBot._activate_quota_backoff(bot)
            loaded = AnvilBot._load_quota_backoff(bot)
            self.assertEqual(loaded, until)
            AnvilBot._clear_quota_backoff(bot)
            self.assertIsNone(AnvilBot._load_quota_backoff(bot))

            reply_msg = MagicMock()
            reply_msg.reply = AsyncMock()
            requeued = await AnvilBot._perform_safe_restart(bot, reply_msg, reexec=False)
            self.assertEqual([j.id for j in requeued], [j_run.id])
            self.assertTrue(bot._shutting_down)
            bot.process_queue.cancel.assert_called_once()
            bot.scan_for_proposals.cancel.assert_called_once()
            reply_msg.reply.assert_awaited_once()
            after = db.get(j_run.id)
            assert after is not None
            self.assertEqual(after.status, "queued")

    async def test_resolve_existing_project_dir_and_pick_reject_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "realproj").mkdir()

            with patch.object(bot_mod, "PROJECTS_ROOT", root):
                for bad in ("..", ".", ".git", "/etc"):
                    self.assertIsNone(AnvilBot._resolve_existing_project_dir(bad))
                self.assertEqual(
                    AnvilBot._resolve_existing_project_dir("realproj"),
                    root / "realproj",
                )

                mock_bot = MagicMock(spec=AnvilBot)
                mock_bot._finalize_project_assignment = AsyncMock()
                view = bot_mod.ProjectRouteView(mock_bot, 1, ["realproj"], "realproj")
                interaction = MagicMock()
                interaction.user = MagicMock(id=1)
                interaction.response = MagicMock()
                interaction.response.send_message = AsyncMock()

                with patch.object(bot_mod, "OWNER_USER_ID", None):
                    await view.handle_pick_existing(interaction, "..")
                    await view.handle_pick_existing(interaction, "/etc")

                mock_bot._finalize_project_assignment.assert_not_called()
                self.assertEqual(interaction.response.send_message.await_count, 2)

    def test_select_scan_targets_rejects_traversal_and_resolves_case_insensitive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "MyApp").mkdir()
            (root / "MyApp" / "main.py").write_text("print('hi')\n", encoding="utf-8")

            bot = MagicMock(spec=AnvilBot)
            bot._resolve_existing_project_dir = AnvilBot._resolve_existing_project_dir

            with patch.object(bot_mod, "PROJECTS_ROOT", root):
                for bad in ("..", "/etc", ".git"):
                    targets, skipped = AnvilBot._select_scan_targets(bot, target_project=bad)
                    self.assertEqual(targets, [])
                    self.assertEqual(skipped, 0)

                targets, skipped = AnvilBot._select_scan_targets(bot, target_project="myapp")
                self.assertEqual(len(targets), 1)
                self.assertEqual(targets[0][0], root / "MyApp")
                self.assertEqual(skipped, 0)

    async def test_finalize_project_assignment_blocks_inbox_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / ".anvil-inbox" / "101"
            inbox.mkdir(parents=True)
            staged_ok = inbox / "ok.png"
            staged_ok.write_bytes(b"png")
            secret = root / "secret.txt"
            secret.write_text("do-not-move", encoding="utf-8")
            proj = root / "app"
            proj.mkdir()

            db = QueueDB(root / "queue.db")
            trav_path = f"{root / '.anvil-inbox'}/101/../../secret.txt"
            job = db.enqueue(
                idea=f"Fix bug\n\nAttached images:\n- {staged_ok}\n- {trav_path}",
                work_dir="",
                status="awaiting_project",
            )

            bot = MagicMock()
            bot.db = db
            bot.sync_progress = AsyncMock()
            bot._schedule_dispatch = MagicMock()

            with patch.object(bot_mod, "PROJECTS_ROOT", root):
                updated = await AnvilBot._finalize_project_assignment(
                    bot, job.id, proj, is_new=False
                )

            assert updated is not None
            self.assertTrue(secret.is_file())
            self.assertFalse((proj / ".anvil-attachments" / "secret.txt").exists())
            self.assertTrue((proj / ".anvil-attachments" / "ok.png").is_file())
            self.assertIn(str(proj / ".anvil-attachments" / "ok.png"), updated.idea)

    async def test_on_message_route_classifier_rejects_traversal_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "realproj").mkdir()
            db = QueueDB(root / "queue.db")

            bot = MagicMock(spec=AnvilBot)
            bot.db = db
            bot._resolve_existing_project_dir = AnvilBot._resolve_existing_project_dir
            bot._save_attachments = AsyncMock(return_value=[])
            bot._build_idea_with_attachments = AnvilBot._build_idea_with_attachments
            bot.sync_progress = AsyncMock()

            message = MagicMock()
            message.id = 555
            message.author = MagicMock(bot=False, id=1)
            message.content = "Fix the login button"
            message.attachments = []
            message.channel = MagicMock()
            message.channel.id = 100
            typing_cm = MagicMock()
            typing_cm.__aenter__ = AsyncMock(return_value=None)
            typing_cm.__aexit__ = AsyncMock(return_value=None)
            message.channel.typing.return_value = typing_cm
            thread = MagicMock(id=900)
            thread.send = AsyncMock()
            message.create_thread = AsyncMock(return_value=thread)
            message.reply = AsyncMock()

            bad_check = MagicMock(
                error="",
                is_new_project=False,
                confidence="high",
                project="..",
                suggested_name="login-fix",
                reason="matched",
            )

            with (
                patch.object(bot_mod, "PROJECTS_ROOT", root),
                patch.object(bot_mod, "IDEAS_CHANNEL_ID", 100),
                patch.object(bot_mod, "PROPOSALS_CHANNEL_ID", 200),
                patch.object(bot_mod, "OWNER_USER_ID", None),
                patch.object(bot_mod, "classify_idea_project", AsyncMock(return_value=bad_check)),
            ):
                await AnvilBot.on_message(bot, message)

            job = db.get(1)
            assert job is not None
            self.assertEqual(job.status, "awaiting_project")
            self.assertEqual(job.work_dir, "")


if __name__ == "__main__":
    unittest.main()
