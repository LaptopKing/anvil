import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runner import (
    PROPOSAL_SCHEMA,
    _extract_proposal_payload,
    build_proposal_command,
    build_stage_command,
    compute_project_fingerprint,
    default_projects_root,
    get_git_change_report,
    git_commit_all,
    is_quota_error,
    parse_stream_json_line,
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

    def test_agy_proposal_command_disables_slash_commands_and_caps_effort(self) -> None:
        cmd = build_proposal_command("agy", "scan", Path("/tmp/demo"))
        assert cmd is not None
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--effort", cmd)
        self.assertIn("low", cmd)
        self.assertIn("--print-timeout", cmd)

        deep_cmd = build_proposal_command("agy", "scan", Path("/tmp/demo"), deep=True)
        assert deep_cmd is not None
        self.assertNotIn("--disable-slash-commands", deep_cmd)
        self.assertIn("high", deep_cmd)

    def test_stage_command_resume_and_stream_json_parser(self) -> None:
        cmd = build_stage_command(
            "agy",
            "follow up",
            Path("/tmp/demo"),
            conversation_id="conv-123",
            effort="high",
        )
        self.assertIn("stream-json", cmd)
        self.assertIn("--conversation", cmd)
        self.assertIn("conv-123", cmd)
        self.assertIn("--effort", cmd)
        self.assertIn("high", cmd)

        conv, status, final = parse_stream_json_line(
            '{"type":"result","conversation_id":"conv-xyz","result":"All tests passed."}'
        )
        self.assertEqual(conv, "conv-xyz")
        self.assertEqual(final, "All tests passed.")
        self.assertIsNone(status)

        _, tool_status, _ = parse_stream_json_line('{"type":"tool_use","name":"read_file"}')
        self.assertIn("read_file", tool_status or "")

        nested_conv, nested_status, nested_final = parse_stream_json_line(
            '{"type":"assistant","message":{"session_id":"sess-9","content":[{"type":"tool_use","name":"run_command"},{"type":"text","text":"Checking tests"}]}}'
        )
        self.assertEqual(nested_conv, "sess-9")
        self.assertIn("run_command", nested_status or "")
        self.assertEqual(nested_final, "Checking tests")

        init_conv, init_status, _ = parse_stream_json_line(
            '{"event":"init","conversation_id":"conv-agy-1","init":{"cwd":"/tmp"}}'
        )
        self.assertEqual(init_conv, "conv-agy-1")
        self.assertIsNotNone(init_status)

        step_conv, step_status, _ = parse_stream_json_line(
            '{"event":"step_update","step_update":{"conversation_id":"conv-agy-1","state":"ACTIVE","step_type":"tool","tool_name":"read_file"}}'
        )
        self.assertEqual(step_conv, "conv-agy-1")
        self.assertIn("read_file", step_status or "")

        res_conv, res_status, res_final = parse_stream_json_line(
            '{"event":"result","result":{"conversation_id":"conv-agy-1","status":"SUCCESS","response":"Changed app.py and 10 tests passed."}}'
        )
        self.assertEqual(res_conv, "conv-agy-1")
        self.assertIsNone(res_status)
        self.assertEqual(res_final, "Changed app.py and 10 tests passed.")

    def test_extract_proposal_payload_handles_direct_and_wrapped_json(self) -> None:
        direct = '{"has_proposal": true, "title": "T", "rationale": "R", "proposed_change": "C"}'
        self.assertEqual(_extract_proposal_payload(direct)["title"], "T")  # type: ignore[index]

        wrapped = (
            '{"type": "result", "structured_output": {"has_proposal": true, '
            '"title": "Wrapped", "rationale": "R", "proposed_change": "C"}}'
        )
        self.assertEqual(_extract_proposal_payload(wrapped)["title"], "Wrapped")  # type: ignore[index]

    def test_is_quota_error_and_fingerprint(self) -> None:
        self.assertTrue(is_quota_error("RESOURCE_EXHAUSTED (code 429): Individual quota reached."))
        self.assertFalse(is_quota_error("SyntaxError: invalid syntax"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("print(1)\n", encoding="utf-8")
            fp1 = compute_project_fingerprint(root)
            self.assertTrue(fp1.startswith("fs:"))
            self.assertEqual(compute_project_fingerprint(root), fp1)

    def test_unknown_harness_raises(self) -> None:
        with self.assertRaises(ValueError):
            build_stage_command("unknown", "hi", Path("/tmp/demo"))

    def test_git_change_report_and_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertIsNone(get_git_change_report(repo))
            subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "new.txt").write_text("hello\n", encoding="utf-8")

            report = get_git_change_report(repo)
            assert report is not None
            self.assertIn("new.txt", report["created"])  # type: ignore[operator]

            ok, _, remote = git_commit_all(repo, "Initial commit")
            self.assertTrue(ok)
            self.assertEqual(remote, "")
            self.assertIsNone(get_git_change_report(repo))

    def test_git_excludes_anvil_scratch_dirs_and_rejects_flag_remote(self) -> None:
        from runner import git_push_current_branch

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / ".anvil-attachments").mkdir()
            (repo / ".anvil-attachments" / "shot.png").write_bytes(b"png")
            (repo / ".anvil-proposals").mkdir()
            (repo / ".anvil-proposals" / "ev.png").write_bytes(b"png")

            self.assertIsNone(get_git_change_report(repo))

            (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
            report = get_git_change_report(repo)
            assert report is not None
            self.assertEqual(report["created"], ["app.py"])

            ok, _, _ = git_commit_all(repo, "Add app")
            self.assertTrue(ok)
            tracked = subprocess.run(
                ["git", "-C", str(repo), "ls-files"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            self.assertEqual(tracked, ["app.py"])

            ok_push, msg_push = git_push_current_branch(repo, "--upload-pack=evil")
            self.assertFalse(ok_push)
            self.assertIn("Invalid git remote name", msg_push)
            ok_empty, _ = git_push_current_branch(repo, "")
            self.assertFalse(ok_empty)

    def test_classify_idea_project_parses_route_json(self) -> None:
        import asyncio
        import json
        from unittest.mock import AsyncMock, patch
        from runner import classify_idea_project

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "notex").mkdir()
            payload = json.dumps(
                {
                    "project": "notex",
                    "confidence": "high",
                    "is_new_project": False,
                    "suggested_name": "notex",
                    "reason": "Mentions markdown note editor",
                }
            ).encode("utf-8")

            mock_proc = AsyncMock()
            mock_proc.returncode = 0
            mock_proc.communicate = AsyncMock(return_value=(payload, b""))

            with patch("runner.asyncio.create_subprocess_exec", return_value=mock_proc):
                res = asyncio.run(
                    classify_idea_project(
                        "Fix markdown preview scroll sync",
                        root,
                        [("notex", "Markdown note app")],
                    )
                )

            self.assertEqual(res.project, "notex")
            self.assertEqual(res.confidence, "high")
            self.assertFalse(res.is_new_project)
            self.assertEqual(res.error, "")

    def test_is_timeout_error_detects_deadline_and_print_timeout(self) -> None:
        from runner import is_timeout_error

        self.assertTrue(is_timeout_error('AGY_ERROR: {"status":"DEADLINE_EXCEEDED","reason":"print_timeout"}'))
        self.assertTrue(is_timeout_error("error: print timeout after 15m0s"))
        self.assertFalse(is_timeout_error("All 12 tests passed"))

    def test_git_push_rejects_detached_head_and_missing_harness_returns_error(self) -> None:
        import asyncio

        from runner import git_push_current_branch, scan_project_for_proposal

        with patch("runner._run_git", return_value=(True, "HEAD")):
            ok, msg = git_push_current_branch(Path("/tmp"), "origin")
            self.assertFalse(ok)
            self.assertIn("detached HEAD", msg)

        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp)
            with patch.dict(
                "os.environ",
                {
                    "AGENT_HARNESS": "custom",
                    "AGENT_PROPOSAL_CMD": "/nonexistent/anvil-missing-bin {prompt}",
                },
            ):
                res = asyncio.run(scan_project_for_proposal(project_dir))
                self.assertIsNone(res.proposal)
                self.assertTrue(bool(res.error))

    def test_scan_project_for_proposal_times_out_hung_subprocess(self) -> None:
        import asyncio
        import os
        from runner import scan_project_for_proposal
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp) / "proj"
            project_dir.mkdir()
            with patch.dict(
                os.environ,
                {
                    "AGENT_HARNESS": "custom",
                    "AGENT_PROPOSAL_CMD": "python3 -c 'import time; time.sleep(5)'",
                },
                clear=False,
            ):
                res = asyncio.run(scan_project_for_proposal(project_dir, timeout_s=0.1))
                self.assertIsNone(res.proposal)
                self.assertIn("timed out", (res.error or "").lower())


if __name__ == "__main__":
    unittest.main()
