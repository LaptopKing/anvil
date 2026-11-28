import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from router import detect_idea_route


class TestIdeaRouter(unittest.TestCase):
    def test_auto_detects_existing_project_from_agents_and_readme(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news = root / "getmynews"
            news.mkdir()
            (news / "AGENTS.md").write_text(
                "# Get My News\nRSS feed aggregator and news topic filter.\n",
                encoding="utf-8",
            )
            other = root / "notex"
            other.mkdir()
            (other / "README.md").write_text("# Notex\nMarkdown note app.\n", encoding="utf-8")

            route = detect_idea_route(
                "This custom rss feed adding isn't the best yet, simplify it.",
                root,
                use_cephalo=False,
            )
            self.assertEqual(route.pipeline, "feature")
            self.assertEqual(route.project_dir, news)

    def test_auto_detects_product_intent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            route = detect_idea_route(
                "Validate demand and pricing for a Hungarian VAT invoice sync SaaS",
                root,
                use_cephalo=False,
            )
            self.assertEqual(route.pipeline, "product")
            self.assertIsNone(route.project_dir)

    def test_explicit_prefix_and_cephalo_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            voice = root / "voicepress"
            voice.mkdir()

            r1 = detect_idea_route("!product Audio memo tool", root, use_cephalo=False)
            self.assertEqual(r1.pipeline, "product")

            r2 = detect_idea_route("voicepress: Add Whisper export", root, use_cephalo=False)
            self.assertEqual(r2.pipeline, "feature")
            self.assertEqual(r2.project_dir, voice)

            with patch("router._cephalo_project_hints", return_value={voice: 3}):
                r3 = detect_idea_route("Fix audio export crash", root, use_cephalo=True)
                self.assertEqual(r3.project_dir, voice)

            r4 = detect_idea_route("!deep !product voicepress: Add AI summary", root, use_cephalo=False)
            self.assertEqual(r4.effort, "high")
            self.assertEqual(r4.pipeline, "product")
            self.assertEqual(r4.project_dir, voice)
            self.assertEqual(r4.task, "Add AI summary")

            r5 = detect_idea_route("!fast Quick typo fix", root, use_cephalo=False)
            self.assertEqual(r5.effort, "low")


if __name__ == "__main__":
    unittest.main()
