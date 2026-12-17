import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from router import detect_idea_route, list_project_summaries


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
            self.assertTrue(r5.needs_confirmation)

    def test_explicit_new_and_missing_project_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "notex").mkdir()
            (root / "notex" / "README.md").write_text("# Notex\nNotes app.\n", encoding="utf-8")

            r_new = detect_idea_route("!new my-app: Build a new CLI", root, use_cephalo=False)
            self.assertTrue(r_new.explicit_new)
            self.assertFalse(r_new.needs_confirmation)
            self.assertEqual(r_new.project_dir, root / "my-app")
            self.assertEqual(r_new.task, "Build a new CLI")

            r_new_prod = detect_idea_route(
                "!new !product Invoice sync tool", root, use_cephalo=False
            )
            self.assertTrue(r_new_prod.explicit_new)
            self.assertEqual(r_new_prod.pipeline, "product")
            self.assertFalse(r_new_prod.needs_confirmation)
            self.assertEqual(r_new_prod.project_dir, root / "invoice-sync-tool")

            r_unknown = detect_idea_route("unknownproj: Fix login bug", root, use_cephalo=False)
            self.assertIsNone(r_unknown.project_dir)
            self.assertTrue(r_unknown.needs_confirmation)
            self.assertEqual(r_unknown.suggested_slug, "unknownproj")
            self.assertEqual(r_unknown.task, "Fix login bug")

            summaries = list_project_summaries(root)
            self.assertEqual(len(summaries), 1)
            self.assertEqual(summaries[0][0], "notex")
            self.assertIn("Notes app", summaries[0][1])

    def test_rejects_traversal_and_hidden_project_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".hidden").mkdir()
            for prefix in ("..", ".", ".hidden"):
                route = detect_idea_route(f"{prefix}: Fix bug", root, use_cephalo=False)
                self.assertIsNone(route.project_dir)
                self.assertTrue(route.needs_confirmation)

    def test_blocks_symlink_escape_from_projects_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "projects"
            root.mkdir()
            external = base / "outside"
            external.mkdir()
            (external / "README.md").write_text("# Outside\nSecret repo.\n", encoding="utf-8")
            (root / "escape").symlink_to(external, target_is_directory=True)

            self.assertEqual(list_project_summaries(root), [])
            route = detect_idea_route("escape: Fix bug", root, use_cephalo=False)
            self.assertIsNone(route.project_dir)
            self.assertTrue(route.needs_confirmation)

    def test_cephalo_project_hints_strips_leading_dashes(self) -> None:
        from unittest.mock import patch
        import router as router_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch("router.shutil.which", return_value="/usr/bin/cephalo"), patch(
                "router.subprocess.run"
            ) as mock_run:
                self.assertEqual(router_mod._cephalo_project_hints("---", root), {})
                mock_run.assert_not_called()

                mock_run.return_value.returncode = 0
                mock_run.return_value.stdout = '{"results": []}'
                router_mod._cephalo_project_hints("--fix billing-api", root)
                called_cmd = mock_run.call_args[0][0]
                self.assertEqual(called_cmd[2], "fix billing-api")

    def test_cephalo_project_hints_guards_missing_root_symlinks_and_bad_items(self) -> None:
        from unittest.mock import patch
        import router as router_mod

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            missing = base / "does-not-exist"
            self.assertEqual(router_mod._cephalo_project_hints("fix bug", missing), {})

            root = base / "projects"
            root.mkdir()
            valid = root / "valid-app"
            valid.mkdir()
            hidden = root / ".hidden-app"
            hidden.mkdir()
            outside = base / "outside-app"
            outside.mkdir()
            escape = root / "escape-app"
            escape.symlink_to(outside, target_is_directory=True)

            payload = (
                '{"results": ["not-a-dict", '
                + '{"content": "'
                + f"{valid} {hidden} {escape}"
                + '"}]}'
            )
            with patch("router.shutil.which", return_value="/usr/bin/cephalo"), patch(
                "router.subprocess.run"
            ) as mock_run:
                mock_run.return_value.returncode = 0
                mock_run.return_value.stdout = payload
                boosts = router_mod._cephalo_project_hints("fix bug", root)
                self.assertEqual(boosts, {valid: 3})


if __name__ == "__main__":
    unittest.main()
