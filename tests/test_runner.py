import unittest
from pathlib import Path
from unittest.mock import patch

from runner import (
    PROPOSAL_SCHEMA,
    build_proposal_command,
    build_stage_command,
    default_projects_root,
    resolve_projects_root,
)


class TestRunner(unittest.TestCase):
    def test_default_projects_root_by_os(self) -> None:
        fake_home = Path("/home/tester")
        with patch("runner.Path.home", return_value=fake_home):
            with patch("runner.platform.system", return_value="Linux"):
                self.assertEqual(default_projects_root(), fake_home / "projects")
            with patch("runner.platform.system", return_value="Darwin"):
                self.assertEqual(default_projects_root(), fake_home / "Projects")
            with patch("runner.platform.system", return_value="Windows"):
                self.assertEqual(default_projects_root(), fake_home / "Projects")

    def test_resolve_projects_root_override(self) -> None:
        self.assertEqual(resolve_projects_root("/tmp/custom-dir"), Path("/tmp/custom-dir"))
        with patch("runner.default_projects_root", return_value=Path("/home/u/projects")):
            self.assertEqual(resolve_projects_root(""), Path("/home/u/projects"))

    def test_build_stage_commands(self) -> None:
        work = Path("/tmp/demo")
        self.assertEqual(build_stage_command("agy", "hi", work)[0], "agy")
        self.assertEqual(build_stage_command("claude", "hi", work)[0], "claude")
        self.assertEqual(build_stage_command("codex", "hi", work)[0], "codex")
        custom = build_stage_command(
            "custom",
            "build it",
            work,
            custom_cmd="my-cli --dir {work_dir} --prompt {prompt}",
        )
        self.assertEqual(custom, ["my-cli", "--dir", "/tmp/demo", "--prompt", "build it"])

    def test_build_proposal_command_includes_schema(self) -> None:
        cmd = build_proposal_command("claude", "scan", Path("/tmp/demo"))
        assert cmd is not None
        self.assertEqual(cmd[0], "claude")
        self.assertIn(PROPOSAL_SCHEMA, cmd)

    def test_unknown_harness_raises(self) -> None:
        with self.assertRaises(ValueError):
            build_stage_command("unknown", "hi", Path("/tmp/demo"))


if __name__ == "__main__":
    unittest.main()
