import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import discord

# Provide dummy env vars before importing bot module-level config
os.environ.setdefault("DISCORD_BOT_TOKEN", "test-token")
os.environ.setdefault("IDEAS_CHANNEL_ID", "1")
os.environ.setdefault("WORK_LOG_CHANNEL_ID", "2")
os.environ.setdefault("APPROVALS_CHANNEL_ID", "3")
os.environ.setdefault("PROPOSALS_CHANNEL_ID", "4")

from bot import (
    EMBED_DESC_LIMIT,
    build_output_payload,
    format_progress_embed,
    is_image_attachment,
    parse_idea_message,
)
from db import Job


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

    def test_parse_idea_message_modes_and_existing_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "getmynews").mkdir()

            p1, t1, d1 = parse_idea_message("Add dark mode", root)
            self.assertEqual((p1, t1, d1), ("feature", "Add dark mode", None))

            p2, t2, d2 = parse_idea_message("!product Invoice sync tool", root)
            self.assertEqual((p2, t2, d2), ("product", "Invoice sync tool", None))

            p3, t3, d3 = parse_idea_message("$ Invoice sync tool", root)
            self.assertEqual((p3, t3, d3), ("product", "Invoice sync tool", None))

            p4, t4, d4 = parse_idea_message("getmynews: Simplify RSS form", root)
            self.assertEqual((p4, t4, d4), ("feature", "Simplify RSS form", root / "getmynews"))


if __name__ == "__main__":
    unittest.main()
