"""Agent harness registry, stage runner, and read-only proposal scanner for Anvil."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import re
import shlex
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from db import Job

QUOTA_ERROR_MARKERS = (
    "resource_exhausted",
    "code 429",
    "429",
    "quota reached",
    "usage limit",
    "rate limit",
)

STYLE_GUARD = (
    "Apply plain, concrete naming and writing rules (no-ai-slop and anti-ai-writing "
    "if installed) to every product name, file name, heading, and sentence of copy. "
    "Use plain, concrete words. Do not invent metrics or fake claims. "
    "If the prompt lists attached image paths, read/inspect those image files first."
)

STAGE_PROMPTS: dict[str, str] = {
    "demand": (
        "Stage: demand validation.\n"
        "Idea: {idea}\n\n"
        "Hard constraints: software-only, zero physical hardware, zero inventory, zero upfront capital.\n"
        "If the idea requires physical hardware manufacturing, recommend NO-GO immediately.\n\n"
        "1. Research real complaints, existing competitors, and what buyers already pay.\n"
        "2. Write a concise `DEMAND.md` with:\n"
        "   - Target buyer & paid benchmark (exact competitor prices).\n"
        "   - First 10 buyers: exact subreddits, communities, directories, or search queries to reach them this week.\n"
        "   - Price point (EUR/USD) and Hungary-ready payment path (Paddle MoR or Stripe + Szamlazz.hu/Billingo).\n"
        "   - Explicit GO or NO-GO recommendation.\n"
        "3. Draft a 1-page waitlist or pre-order landing page in `landing/index.html`.\n"
        f"4. {STYLE_GUARD}\n"
        "Return a concise Go/No-Go summary for the #approvals gate."
    ),
    "build": (
        "Stage: build.\n"
        "Task: {idea}\n\n"
        "Treat this as a feature, fix, or tool in this directory:\n"
        "1. Inspect the existing repo (if any) without breaking existing behavior or processes.\n"
        "2. Implement the smallest clean, working change.\n"
        "3. Do NOT add billing, Paddle/Stripe, or marketing landing pages unless the task explicitly asks for them.\n"
        "4. Write and run automated tests; fix any failures before finishing.\n"
        f"5. {STYLE_GUARD}\n"
        "Return the exact files changed, test results, and how to preview or verify locally."
    ),
    "build_product": (
        "Stage: build MVP.\n"
        "Idea: {idea}\n\n"
        "Read `DEMAND.md` first.\n"
        "1. Build the smallest working MVP in this directory.\n"
        "2. Wire checkout/billing (Paddle or Stripe test mode) and a clean healthcheck.\n"
        "3. Write and run automated tests; fix any failures before finishing.\n"
        f"4. {STYLE_GUARD}\n"
        "Return the exact files changed, test results, and how to preview locally."
    ),
    "content": (
        "Stage: content and search pages.\n"
        "Idea: {idea}\n\n"
        "Read `DEMAND.md` and the current app.\n"
        "1. Write 2-3 high-intent landing or comparison pages targeting real buyer queries.\n"
        "2. Add valid JSON-LD schema and clean meta tags.\n"
        f"3. {STYLE_GUARD}\n"
        "Return the list of pages written and the exact target queries."
    ),
    "iterate": (
        "Stage: iterate from feedback.\n"
        "Idea: {idea}\n\n"
        "1. Review `FEEDBACK.md` (if present), open issues, and test coverage.\n"
        "2. Implement the highest-impact fix or improvement.\n"
        "3. Run the full test suite.\n"
        f"4. {STYLE_GUARD}\n"
        "Return what changed and the test output."
    ),
}

PROPOSAL_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "has_proposal": {"type": "boolean"},
            "category": {
                "type": "string",
                "enum": ["bug", "security", "ui_ux", "performance", "feature"],
            },
            "title": {"type": "string"},
            "rationale": {"type": "string"},
            "proposed_change": {"type": "string"},
            "evidence_paths": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "required": [
            "has_proposal",
            "category",
            "title",
            "rationale",
            "proposed_change",
            "evidence_paths",
        ],
        "additionalProperties": False,
    }
)


ROUTE_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "project": {"type": ["string", "null"]},
            "confidence": {
                "type": "string",
                "enum": ["high", "medium", "low"],
            },
            "is_new_project": {"type": "boolean"},
            "suggested_name": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": [
            "project",
            "confidence",
            "is_new_project",
            "suggested_name",
            "reason",
        ],
        "additionalProperties": False,
    }
)


@dataclass(frozen=True)
class RouteCheckResult:
    """Outcome of a lightweight read-only project routing check."""

    project: str | None = None
    confidence: str = "low"
    is_new_project: bool = False
    suggested_name: str = ""
    reason: str = ""
    error: str = ""
    quota_exhausted: bool = False


@dataclass(frozen=True)
class HarnessSpec:
    """Command templates for a CLI agent harness."""

    stage_args: tuple[str, ...]
    proposal_args: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ProposalScanResult:
    """Outcome of a read-only proposal scan for one project directory."""

    proposal: dict[str, object] | None = None
    error: str = ""
    quota_exhausted: bool = False


HARNESSES: dict[str, HarnessSpec] = {
    "agy": HarnessSpec(
        stage_args=(
            "agy",
            "-p",
            "{prompt}",
            "--mode",
            "accept-edits",
            "--print-timeout",
            "{stage_timeout}",
            "--sandbox",
            "--output-format",
            "stream-json",
            "--add-dir",
            "{work_dir}",
        ),
        proposal_args=(
            "agy",
            "-p",
            "{prompt}",
            "--mode",
            "plan",
            "--disable-slash-commands",
            "--effort",
            "low",
            "--print-timeout",
            "{proposal_timeout}",
            "--sandbox",
            "--output-format",
            "json",
            "--json-schema",
            "{schema}",
            "--add-dir",
            "{work_dir}",
        ),
    ),
    "claude": HarnessSpec(
        stage_args=(
            "claude",
            "-p",
            "{prompt}",
            "--permission-mode",
            "acceptEdits",
            "--output-format",
            "text",
        ),
        proposal_args=(
            "claude",
            "-p",
            "{prompt}",
            "--permission-mode",
            "plan",
            "--output-format",
            "json",
            "--json-schema",
            "{schema}",
        ),
    ),
    "codex": HarnessSpec(
        stage_args=("codex", "exec", "{prompt}", "--full-auto"),
        proposal_args=("codex", "exec", "{prompt}", "--sandbox", "read-only"),
    ),
}


def default_projects_root() -> Path:
    """Return ~/projects on Linux and ~/Projects on macOS/Windows."""
    folder = "Projects" if platform.system() in ("Darwin", "Windows") else "projects"
    return Path.home() / folder


def resolve_projects_root(configured: str | None = None) -> Path:
    """Use configured PROJECTS_ROOT if non-empty, otherwise the OS default."""
    raw = (configured if configured is not None else os.environ.get("PROJECTS_ROOT", "")).strip()
    return Path(raw).expanduser() if raw else default_projects_root()


def _format_args(template: tuple[str, ...], **values: str) -> list[str]:
    return [part.format(**values) for part in template]


def is_quota_error(text: str) -> bool:
    """Return True when CLI output indicates an API quota or rate-limit failure."""
    lowered = text.lower()
    return any(marker in lowered for marker in QUOTA_ERROR_MARKERS)


TIMEOUT_ERROR_MARKERS = (
    "print_timeout",
    "deadline_exceeded",
    "print timeout after",
    "timed out",
)


def is_timeout_error(text: str) -> bool:
    """Return True when CLI output indicates a timeout / deadline exceeded error."""
    lowered = text.lower()
    return any(marker in lowered for marker in TIMEOUT_ERROR_MARKERS)


def compute_project_fingerprint(project_dir: Path) -> str:
    """Return a cheap fingerprint of project state so unchanged repos are not re-scanned."""
    if not project_dir.is_dir():
        return ""
    if (project_dir / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(project_dir), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            status = subprocess.run(
                ["git", "-C", str(project_dir), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0:
                digest = hashlib.sha256(
                    f"{proc.stdout.strip()}\n{status.stdout}".encode("utf-8", errors="replace")
                ).hexdigest()[:16]
                return f"git:{digest}"
        except (OSError, subprocess.SubprocessError):
            pass

    entries: list[str] = []
    try:
        for child in sorted(project_dir.iterdir()):
            if child.name.startswith(".") or child.name in ("node_modules", "__pycache__", ".venv", "venv"):
                continue
            try:
                st = child.stat()
                entries.append(f"{child.name}:{int(st.st_mtime)}:{st.st_size}")
            except OSError:
                continue
    except OSError:
        return ""
    digest = hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()[:16]
    return f"fs:{digest}"


def _run_git(work_dir: Path, *args: str, timeout: float = 15.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(work_dir), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = "\n".join(p for p in (proc.stdout.strip(), proc.stderr.strip()) if p)
        return proc.returncode == 0, out
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


ANVIL_GIT_EXCLUDES = (":!.anvil-attachments", ":!.anvil-proposals")


def get_git_change_report(work_dir: Path) -> dict[str, object] | None:
    """Return branch, created/modified/deleted files, and diffstat if work_dir is a dirty git repo."""
    ok, inside = _run_git(work_dir, "rev-parse", "--is-inside-work-tree")
    if not ok or inside.strip() != "true":
        return None
    ok_status, status_out = _run_git(
        work_dir, "status", "--porcelain", "--", ".", *ANVIL_GIT_EXCLUDES
    )
    if not ok_status or not status_out.strip():
        return None

    created: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    for line in status_out.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        path = line[3:].strip()
        if "?" in code or "A" in code:
            created.append(path)
        elif "D" in code:
            deleted.append(path)
        else:
            modified.append(path)

    _, branch = _run_git(work_dir, "rev-parse", "--abbrev-ref", "HEAD")
    _, diff_stat = _run_git(work_dir, "diff", "--stat")
    return {
        "branch": branch.strip() or "HEAD",
        "created": created,
        "modified": modified,
        "deleted": deleted,
        "diff_stat": diff_stat.strip(),
    }


def git_commit_all(work_dir: Path, message: str) -> tuple[bool, str, str]:
    """Stage all changes and commit; return (ok, output, remote_name)."""
    ok_add, add_out = _run_git(work_dir, "add", "-A", "--", ".", *ANVIL_GIT_EXCLUDES)
    if not ok_add:
        return False, add_out or "git add failed", ""
    ok_commit, commit_out = _run_git(work_dir, "commit", "-m", message)
    if not ok_commit:
        return False, commit_out or "git commit failed", ""
    _, remotes = _run_git(work_dir, "remote")
    remote_list = [r.strip() for r in remotes.splitlines() if r.strip()]
    remote_name = "origin" if "origin" in remote_list else (remote_list[0] if remote_list else "")
    return True, commit_out, remote_name


def git_push_current_branch(work_dir: Path, remote_name: str = "origin") -> tuple[bool, str]:
    """Push the current branch to remote_name (setting upstream if needed)."""
    remote_clean = remote_name.strip()
    if not remote_clean or remote_clean.startswith("-") or any(ch.isspace() for ch in remote_clean):
        return False, f"Invalid git remote name: {remote_name!r}"
    ok_branch, branch = _run_git(work_dir, "rev-parse", "--abbrev-ref", "HEAD")
    branch_name = branch.strip() if ok_branch else ""
    if not ok_branch or not branch_name or branch_name == "HEAD":
        return False, "Cannot push from detached HEAD."
    if branch_name.startswith("-"):
        return False, f"Invalid git branch name: {branch_name!r}"
    ok_push, push_out = _run_git(
        work_dir, "push", "-u", "--", remote_clean, branch_name, timeout=30.0
    )
    return ok_push, push_out or ("Pushed." if ok_push else "git push failed")


def _extract_json_payload(
    raw_stdout: str, required_key: str
) -> dict[str, object] | None:
    """Parse direct or envelope-wrapped JSON containing `required_key`."""
    text = raw_stdout.strip()
    if not text:
        return None

    def _try_loads(candidate: str) -> object:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            return None

    parsed = _try_loads(text)
    if parsed is None:
        fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        if fence_match:
            parsed = _try_loads(fence_match.group(1))

    if not isinstance(parsed, dict):
        return None

    if required_key in parsed:
        return parsed

    for key in ("structured_output", "output", "result"):
        nested = parsed.get(key)
        if isinstance(nested, dict) and required_key in nested:
            return nested
        if isinstance(nested, str):
            nested_parsed = _extract_json_payload(nested, required_key)
            if nested_parsed is not None:
                return nested_parsed

    return None


def _extract_proposal_payload(raw_stdout: str) -> dict[str, object] | None:
    """Parse direct or envelope-wrapped JSON returned by a proposal harness."""
    return _extract_json_payload(raw_stdout, "has_proposal")


def _append_agy_overrides(
    cmd: list[str],
    is_proposal: bool,
    conversation_id: str = "",
    effort: str = "",
    deep_proposal: bool = False,
) -> list[str]:
    if conversation_id.strip():
        cmd.extend(["--conversation", conversation_id.strip()])

    eff = effort.strip() or ("" if is_proposal else os.environ.get("AGY_EFFORT", "").strip())
    if is_proposal and deep_proposal:
        model = os.environ.get("AGY_DEEP_MODEL", "").strip() or os.environ.get("AGY_MODEL", "").strip()
        if not eff:
            eff = "high"
    elif is_proposal:
        model = os.environ.get("AGY_PROPOSAL_MODEL", "").strip() or os.environ.get("AGY_MODEL", "").strip()
    elif eff == "low":
        model = os.environ.get("AGY_FAST_MODEL", "").strip() or os.environ.get("AGY_MODEL", "").strip()
    elif eff == "high":
        model = os.environ.get("AGY_DEEP_MODEL", "").strip() or os.environ.get("AGY_MODEL", "").strip()
    else:
        model = os.environ.get("AGY_MODEL", "").strip()

    if model:
        cmd.extend(["--model", model])
    if eff:
        cmd.extend(["--effort", eff])
    return cmd


def build_stage_command(
    harness: str,
    prompt: str,
    work_dir: Path,
    custom_cmd: str = "",
    conversation_id: str = "",
    effort: str = "",
) -> list[str]:
    """Build the argv list for running a job stage on the selected harness."""
    name = harness.strip().lower() or "agy"
    if name == "custom":
        if not custom_cmd.strip():
            raise ValueError("AGENT_CMD must be set when AGENT_HARNESS=custom")
        parts = tuple(shlex.split(custom_cmd))
        return _format_args(parts, prompt=prompt, work_dir=str(work_dir))

    spec = HARNESSES.get(name)
    if not spec:
        supported = ", ".join((*HARNESSES.keys(), "custom"))
        raise ValueError(f"Unsupported AGENT_HARNESS '{harness}'. Supported: {supported}")
    stage_timeout = os.environ.get("AGY_STAGE_TIMEOUT", "900s").strip() or "900s"
    cmd = _format_args(
        spec.stage_args,
        prompt=prompt,
        work_dir=str(work_dir),
        stage_timeout=stage_timeout,
    )
    if name == "agy":
        _append_agy_overrides(
            cmd,
            is_proposal=False,
            conversation_id=conversation_id,
            effort=effort,
        )
    return cmd


def build_proposal_command(
    harness: str,
    prompt: str,
    project_dir: Path,
    custom_cmd: str = "",
    deep: bool = False,
    schema: str = PROPOSAL_SCHEMA,
) -> list[str] | None:
    """Build the argv list for a read-only proposal or routing check, or None if unsupported."""
    name = harness.strip().lower() or "agy"
    if name == "custom":
        if not custom_cmd.strip():
            return None
        parts = tuple(shlex.split(custom_cmd))
        return _format_args(parts, prompt=prompt, work_dir=str(project_dir), schema=schema)

    spec = HARNESSES.get(name)
    if not spec or not spec.proposal_args:
        return None
    if name == "agy" and deep:
        deep_timeout = os.environ.get("AGY_DEEP_PROPOSAL_TIMEOUT", "600s").strip() or "600s"
        cmd = [
            "agy",
            "-p",
            prompt,
            "--mode",
            "plan",
            "--print-timeout",
            deep_timeout,
            "--sandbox",
            "--output-format",
            "json",
            "--json-schema",
            schema,
            "--add-dir",
            str(project_dir),
        ]
        _append_agy_overrides(cmd, is_proposal=True, deep_proposal=True)
        return cmd

    proposal_timeout = os.environ.get("AGY_PROPOSAL_TIMEOUT", "120s").strip() or "120s"
    cmd = _format_args(
        spec.proposal_args,
        prompt=prompt,
        work_dir=str(project_dir),
        schema=schema,
        proposal_timeout=proposal_timeout,
    )
    if name == "agy":
        _append_agy_overrides(cmd, is_proposal=True, deep_proposal=False)
    return cmd


def _extract_stream_text_and_tools(value: object) -> tuple[str | None, str | None]:
    """Extract (text, tool_summary) from string, dict, or content-block list."""
    if isinstance(value, str):
        cleaned = value.strip()
        return (cleaned or None), None
    if isinstance(value, dict):
        btype = str(value.get("type", "")).lower()
        if btype in ("tool_use", "tool_call"):
            name = value.get("name") or value.get("tool_name") or "tool"
            return None, f"Running `{name}`..."
        if btype == "thinking":
            return None, "Thinking..."
        for key in ("text", "content", "result"):
            if key in value:
                txt, tool = _extract_stream_text_and_tools(value[key])
                if txt or tool:
                    return txt, tool
        return None, None
    if isinstance(value, list):
        texts: list[str] = []
        tools: list[str] = []
        for item in value:
            txt, tool = _extract_stream_text_and_tools(item)
            if txt:
                texts.append(txt)
            if tool:
                tools.append(tool)
        return ("\n".join(texts).strip() or None), (tools[-1] if tools else None)
    return None, None


def parse_stream_json_line(line: str) -> tuple[str | None, str | None, str | None]:
    """Extract (conversation_id, live_status, final_text) from one NDJSON line."""
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None, stripped or None, None
    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError:
        return None, stripped, None
    if not isinstance(obj, dict):
        return None, None, None

    conv_id: str | None = None
    for source in (
        obj,
        obj.get("step_update"),
        obj.get("result") if isinstance(obj.get("result"), dict) else None,
        obj.get("message"),
        obj.get("data"),
    ):
        if not isinstance(source, dict):
            continue
        for key in ("conversation_id", "conversationId", "session_id", "sessionId"):
            val = source.get(key)
            if isinstance(val, str) and val.strip():
                conv_id = val.strip()
                break
        if conv_id:
            break

    live_status: str | None = None
    final_text: str | None = None
    event_name = str(obj.get("event", "")).lower()
    event_type = str(obj.get("type", "")).lower()

    if event_name == "result" and isinstance(obj.get("result"), dict):
        res_obj = obj["result"]
        resp = res_obj.get("response") or res_obj.get("text") or res_obj.get("content")
        if isinstance(resp, str) and resp.strip():
            final_text = resp.strip()
        return conv_id, None, final_text

    if event_name == "step_update" and isinstance(obj.get("step_update"), dict):
        su = obj["step_update"]
        step_type = str(su.get("step_type", "")).lower()
        state = str(su.get("state", "")).lower()
        if step_type == "tool":
            tool_name = su.get("tool_name") or (
                su.get("tool_info", {}).get("name")
                if isinstance(su.get("tool_info"), dict)
                else None
            ) or "tool"
            if state == "active":
                live_status = f"Running `{tool_name}`..."
        elif step_type == "agent_response":
            delta = su.get("text_delta")
            if isinstance(delta, str) and delta.strip():
                live_status = delta.strip().splitlines()[-1][:180]
        return conv_id, live_status, None

    if event_name == "init":
        return conv_id, "Session initialized...", None

    if event_type == "result":
        txt, _ = _extract_stream_text_and_tools(
            obj.get("result") or obj.get("text") or obj.get("content") or obj.get("message")
        )
        if txt:
            final_text = txt
    elif event_type in ("tool_use", "tool_call"):
        tool_name = obj.get("name") or obj.get("tool_name") or "tool"
        live_status = f"Running `{tool_name}`..."
    else:
        tool_calls = obj.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            names = [
                str(tc.get("name", "tool"))
                for tc in tool_calls[:3]
                if isinstance(tc, dict)
            ]
            if names:
                live_status = f"Using {', '.join(f'`{n}`' for n in names)}..."

        for candidate_key in ("message", "content", "text", "delta", "data"):
            if candidate_key not in obj:
                continue
            txt, tool = _extract_stream_text_and_tools(obj[candidate_key])
            if tool and not live_status:
                live_status = tool
            if txt:
                if event_type in ("assistant", "message", "planner_response", "final"):
                    final_text = txt
                if not live_status:
                    live_status = txt.splitlines()[-1][:240]
                break

    return conv_id, live_status, final_text


def build_stage_prompt(job: Job, recovery_note: str = "") -> str:
    """Build the stage prompt for a job, handling recovery and follow-up modes."""
    hang_guard = (
        "Never run unbounded commands that can stall (for example, pass `-nostdin` and "
        "an explicit timeout like `timeout 180s` to `ffmpeg` or render scripts, and inspect "
        "logs immediately if progress stalls)."
    )
    if recovery_note.strip():
        return (
            "SELF-HEAL RECOVERY: The previous attempt failed or timed out.\n"
            f"Error details:\n{recovery_note.strip()}\n\n"
            "Diagnose why the previous command/script stalled or failed (inspect any referenced "
            "log or script), fix the root cause, verify it completes cleanly, and finish the "
            f"original task:\n{job.idea}\n\n{hang_guard}\n{STYLE_GUARD}"
        )
    if bool(job.conversation_id):
        return (
            f"Follow-up request from the user:\n{job.idea}\n\n"
            f"{hang_guard}\n{STYLE_GUARD}"
        )
    prompt_key = (
        "build_product"
        if (job.stage == "build" and job.pipeline == "product")
        else job.stage
    )
    return f"{STAGE_PROMPTS[prompt_key].format(idea=job.idea)}\n{hang_guard}"


async def run_stage(
    job: Job,
    on_progress: Callable[[float, str], Awaitable[None]] | None = None,
    progress_interval: float = 4.0,
    recovery_note: str = "",
) -> tuple[bool, str, str]:
    """Run the configured agent harness for the given job's current stage."""
    work_dir = Path(job.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    prompt = build_stage_prompt(job, recovery_note=recovery_note)

    harness = os.environ.get("AGENT_HARNESS", "agy")
    custom_cmd = os.environ.get("AGENT_CMD", "")
    cmd = build_stage_command(
        harness,
        prompt,
        work_dir,
        custom_cmd=custom_cmd,
        conversation_id=job.conversation_id or "",
        effort=job.effort,
    )

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(work_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=10 * 1024 * 1024,
        )
    except OSError as exc:
        return False, str(exc), job.conversation_id or ""

    out_lines: list[str] = []
    err_lines: list[str] = []
    last_line = ""
    captured_conv_id = job.conversation_id or ""
    final_stream_text = ""
    is_stream_json = "--output-format" in cmd and "stream-json" in cmd
    start = time.monotonic()

    async def _read_stream(
        stream: asyncio.StreamReader | None,
        target: list[str],
        parse_ndjson: bool = False,
    ) -> None:
        nonlocal last_line, captured_conv_id, final_stream_text
        if stream is None:
            return
        while True:
            raw = await stream.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            target.append(line)
            if parse_ndjson:
                conv_id, live_status, final_text = parse_stream_json_line(line)
                if conv_id:
                    captured_conv_id = conv_id
                if live_status:
                    last_line = live_status
                if final_text:
                    final_stream_text = final_text
            else:
                stripped = line.strip()
                if stripped:
                    last_line = stripped

    async def _heartbeat() -> None:
        if on_progress is None:
            return
        while proc.returncode is None:
            await asyncio.sleep(progress_interval)
            if proc.returncode is not None:
                break
            await on_progress(time.monotonic() - start, last_line)

    hb_task = asyncio.create_task(_heartbeat())
    await asyncio.gather(
        _read_stream(proc.stdout, out_lines, parse_ndjson=is_stream_json),
        _read_stream(proc.stderr, err_lines, parse_ndjson=False),
    )
    await proc.wait()
    hb_task.cancel()
    try:
        await hb_task
    except asyncio.CancelledError:
        pass

    out_text = final_stream_text or "\n".join(out_lines).strip()
    err_text = "\n".join(err_lines).strip()

    if proc.returncode != 0:
        combined = "\n".join(part for part in (out_text, err_text) if part)
        return False, combined or f"{cmd[0]} exited with code {proc.returncode}", captured_conv_id

    return True, out_text or "(no output)", captured_conv_id


async def scan_project_for_proposal(
    project_dir: Path,
    recent_titles: list[str] | None = None,
    deep: bool = False,
    timeout_s: float | None = None,
) -> ProposalScanResult:
    """Inspect a project read-only and return one concrete bugfix or growth proposal."""
    if not project_dir.is_dir():
        return ProposalScanResult()

    harness = os.environ.get("AGENT_HARNESS", "agy")
    custom_cmd = os.environ.get("AGENT_PROPOSAL_CMD", "")
    avoid_block = ""
    if recent_titles:
        titles_list = "\n".join(f"- {t}" for t in recent_titles[:12])
        avoid_block = f"\nDo NOT repeat any of these previously proposed titles:\n{titles_list}\n"

    if deep:
        mode_guidance = (
            "You are in DEEP RESEARCH mode: inspect the codebase thoroughly, run read-only checks "
            "or tests if helpful, and if logical, use web/deep research on this app's genre and "
            "best-in-class alternatives to discover high-leverage improvements."
        )
    else:
        mode_guidance = (
            "Constraints: do NOT invoke subagents, do NOT run full test suites, and keep inspection "
            "concise (key config, entry points, and core UX/pipeline files)."
        )

    evidence_dir = project_dir / ".anvil-proposals"
    prompt = (
        f"Inspect the project in `{project_dir}` without modifying any project source files.\n"
        "NEVER implement or patch fixes directly; every bug, vulnerability, UI/UX issue, or "
        "improvement must be returned as a proposal for human approval.\n"
        f"{mode_guidance}\n"
        "Two-tier evaluation:\n"
        "1. First check for real vulnerabilities, bugs, obvious errors, or UI/UX mistakes.\n"
        "   For UI/UX problems in a web/UI app, if you can reproduce the issue locally "
        f"(e.g. Playwright/browser), save a screenshot (.png/.webp) or short video (.webm/.mp4/.gif) "
        f"into `{evidence_dir}` (or `/tmp/anvil-evidence`) and include its path(s) in `evidence_paths`.\n"
        "2. If none stand out (or if health looks solid), research/analyze the project's genre "
        "and purpose and propose ONE concrete way to make it faster, more precise, more "
        "interesting, or significantly better for the user.\n"
        f"{avoid_block}"
        "Set `evidence_paths` to `[]` if no screenshot/video was captured. "
        "If nothing concrete stands out, set has_proposal to false. "
        "Return ONLY JSON matching the schema.\n"
        f"{STYLE_GUARD}"
    )
    cmd = build_proposal_command(
        harness,
        prompt,
        project_dir,
        custom_cmd=custom_cmd,
        deep=deep,
    )
    if not cmd:
        return ProposalScanResult()

    effective_timeout = timeout_s if timeout_s is not None else (660.0 if deep else 180.0)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(project_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=effective_timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return ProposalScanResult(error=f"Proposal scan timed out after {int(effective_timeout)}s.")
    except OSError as exc:
        return ProposalScanResult(error=str(exc))
    out_text = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()
    combined = "\n".join(part for part in (out_text, err_text) if part)

    if proc.returncode != 0:
        return ProposalScanResult(
            error=combined or f"{cmd[0]} exited with code {proc.returncode}",
            quota_exhausted=is_quota_error(combined),
        )

    payload = _extract_proposal_payload(out_text)
    if payload is None:
        return ProposalScanResult(
            error="Proposal output did not match expected JSON schema.",
            quota_exhausted=is_quota_error(combined),
        )

    if not payload.get("has_proposal"):
        return ProposalScanResult()
    return ProposalScanResult(proposal=payload)


async def classify_idea_project(
    idea: str,
    projects_root: Path,
    candidates: list[tuple[str, str]],
    timeout_s: float = 45.0,
) -> RouteCheckResult:
    """Run a fast read-only check to see if an idea belongs to an existing project or is new."""
    if not projects_root.is_dir():
        return RouteCheckResult(
            project=None,
            confidence="low",
            is_new_project=True,
            reason="Projects root does not exist yet.",
        )

    harness = os.environ.get("AGENT_HARNESS", "agy")
    custom_cmd = os.environ.get("AGENT_PROPOSAL_CMD", "")
    project_lines = "\n".join(f"- `{name}`: {summary}" for name, summary in candidates) or "(none)"
    prompt = (
        "You are routing a user's incoming idea/task to the right project folder.\n"
        "Not every idea is a new project! Most ideas are bug fixes, features, or improvements "
        "for an existing project.\n"
        f"Existing projects in `{projects_root}`:\n"
        f"{project_lines}\n\n"
        f"Incoming idea/task:\n{idea}\n\n"
        "Constraints: do NOT modify any files, do NOT invoke subagents, and only inspect files "
        "if strictly needed. Decide whether this clearly belongs to ONE of the existing projects "
        "above (`confidence: \"high\"`, `is_new_project: false`), is ambiguous/unclear "
        "(`confidence: \"medium\"` or `\"low\"`), or is genuinely a brand-new standalone project "
        "(`is_new_project: true`, `project: null`, with a short kebab-case `suggested_name`).\n"
        "Return ONLY JSON matching the schema."
    )
    cmd = build_proposal_command(
        harness,
        prompt,
        projects_root,
        custom_cmd=custom_cmd,
        deep=False,
        schema=ROUTE_SCHEMA,
    )
    if not cmd:
        return RouteCheckResult(error="Routing harness unavailable.")

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(projects_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return RouteCheckResult(error=f"Route check timed out after {int(timeout_s)}s.")
    except OSError as exc:
        return RouteCheckResult(error=str(exc))

    out_text = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()
    combined = "\n".join(part for part in (out_text, err_text) if part)

    if proc.returncode != 0:
        return RouteCheckResult(
            error=combined or f"{cmd[0]} exited with code {proc.returncode}",
            quota_exhausted=is_quota_error(combined),
        )

    payload = _extract_json_payload(out_text, "confidence")
    if payload is None:
        return RouteCheckResult(
            error="Route check output did not match expected JSON schema.",
            quota_exhausted=is_quota_error(combined),
        )

    raw_project = payload.get("project")
    project_name = str(raw_project).strip() if isinstance(raw_project, str) and raw_project.strip() else None
    confidence = str(payload.get("confidence", "low")).strip().lower()
    if confidence not in ("high", "medium", "low"):
        confidence = "low"
    is_new = bool(payload.get("is_new_project", False))
    suggested_name = str(payload.get("suggested_name", "")).strip()
    reason = str(payload.get("reason", "")).strip()

    return RouteCheckResult(
        project=project_name,
        confidence=confidence,
        is_new_project=is_new,
        suggested_name=suggested_name,
        reason=reason,
    )
