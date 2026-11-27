"""Agent harness registry, stage runner, and read-only proposal scanner for Anvil."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from db import Job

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
            "title": {"type": "string"},
            "rationale": {"type": "string"},
            "proposed_change": {"type": "string"},
        },
        "required": ["has_proposal", "title", "rationale", "proposed_change"],
        "additionalProperties": False,
    }
)


@dataclass(frozen=True)
class HarnessSpec:
    """Command templates for a CLI agent harness."""

    stage_args: tuple[str, ...]
    proposal_args: tuple[str, ...] | None = None


HARNESSES: dict[str, HarnessSpec] = {
    "agy": HarnessSpec(
        stage_args=(
            "agy",
            "-p",
            "{prompt}",
            "--mode",
            "accept-edits",
            "--sandbox",
            "--output-format",
            "text",
            "--add-dir",
            "{work_dir}",
        ),
        proposal_args=(
            "agy",
            "-p",
            "{prompt}",
            "--mode",
            "plan",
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


def build_stage_command(
    harness: str,
    prompt: str,
    work_dir: Path,
    custom_cmd: str = "",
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
    return _format_args(spec.stage_args, prompt=prompt, work_dir=str(work_dir))


def build_proposal_command(
    harness: str,
    prompt: str,
    project_dir: Path,
    custom_cmd: str = "",
) -> list[str] | None:
    """Build the argv list for a read-only proposal scan, or None if unsupported."""
    name = harness.strip().lower() or "agy"
    if name == "custom":
        if not custom_cmd.strip():
            return None
        parts = tuple(shlex.split(custom_cmd))
        return _format_args(parts, prompt=prompt, work_dir=str(project_dir), schema=PROPOSAL_SCHEMA)

    spec = HARNESSES.get(name)
    if not spec or not spec.proposal_args:
        return None
    return _format_args(
        spec.proposal_args,
        prompt=prompt,
        work_dir=str(project_dir),
        schema=PROPOSAL_SCHEMA,
    )


async def run_stage(
    job: Job,
    on_progress: Callable[[float, str], Awaitable[None]] | None = None,
    progress_interval: float = 8.0,
) -> tuple[bool, str]:
    """Run the configured agent harness for the given job's current stage."""
    work_dir = Path(job.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    prompt_key = "build_product" if (job.stage == "build" and job.pipeline == "product") else job.stage
    prompt = STAGE_PROMPTS[prompt_key].format(idea=job.idea)
    harness = os.environ.get("AGENT_HARNESS", "agy")
    custom_cmd = os.environ.get("AGENT_CMD", "")
    cmd = build_stage_command(harness, prompt, work_dir, custom_cmd=custom_cmd)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(work_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    out_lines: list[str] = []
    err_lines: list[str] = []
    last_line = ""
    start = time.monotonic()

    async def _read_stream(stream: asyncio.StreamReader | None, target: list[str]) -> None:
        nonlocal last_line
        if stream is None:
            return
        while True:
            raw = await stream.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            target.append(line)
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
        _read_stream(proc.stdout, out_lines),
        _read_stream(proc.stderr, err_lines),
    )
    await proc.wait()
    hb_task.cancel()
    try:
        await hb_task
    except asyncio.CancelledError:
        pass

    out_text = "\n".join(out_lines).strip()
    err_text = "\n".join(err_lines).strip()

    if proc.returncode != 0:
        combined = "\n".join(part for part in (out_text, err_text) if part)
        return False, combined or f"{cmd[0]} exited with code {proc.returncode}"

    return True, out_text or "(no output)"


async def scan_project_for_proposal(project_dir: Path) -> dict[str, object] | None:
    """Inspect a project read-only and return one concrete improvement proposal, if any."""
    if not project_dir.is_dir():
        return None

    harness = os.environ.get("AGENT_HARNESS", "agy")
    custom_cmd = os.environ.get("AGENT_PROPOSAL_CMD", "")
    prompt = (
        f"Inspect the project in `{project_dir}` without modifying any files.\n"
        "Find at most ONE concrete, high-value improvement (a bug, missing test, "
        "broken conversion step, or security/checkout gap). If nothing stands out, "
        "set has_proposal to false. Return ONLY JSON matching the schema.\n"
        f"{STYLE_GUARD}"
    )
    cmd = build_proposal_command(harness, prompt, project_dir, custom_cmd=custom_cmd)
    if not cmd:
        return None

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(project_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return None

    try:
        payload = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None

    if not isinstance(payload, dict) or not payload.get("has_proposal"):
        return None
    return payload
