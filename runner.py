"""Stage runner and read-only proposal scanner for Anvil."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from db import Job

STYLE_GUARD = (
    "Apply the no-ai-slop and anti-ai-writing skills to every product name, "
    "file name, heading, and sentence of copy. Use plain, concrete words. "
    "Do not invent metrics or fake claims."
)

STAGE_PROMPTS: dict[str, str] = {
    "demand": (
        "Stage: demand validation.\n"
        "Idea: {idea}\n\n"
        "1. Research real complaints, existing competitors, and willingness to pay.\n"
        "2. Write a short demand brief in `DEMAND.md` with concrete evidence, "
        "target buyer, price point (EUR/USD), and payment path (Paddle MoR or Stripe + Szamlazz.hu/Billingo for Hungary).\n"
        "3. Draft a 1-page waitlist or pre-order landing page in `landing/index.html`.\n"
        f"4. {STYLE_GUARD}\n"
        "Return a concise summary for the #approvals gate."
    ),
    "build": (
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


async def run_stage(job: Job) -> tuple[bool, str]:
    """Run `agy -p` for the given job's current stage."""
    work_dir = Path(job.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    template = STAGE_PROMPTS[job.stage]
    prompt = template.format(idea=job.idea)

    proc = await asyncio.create_subprocess_exec(
        "agy",
        "-p",
        prompt,
        "--mode",
        "auto",
        "--sandbox",
        "--output-format",
        "text",
        "--add-dir",
        str(work_dir),
        cwd=str(work_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    out_text = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()

    if proc.returncode != 0:
        combined = "\n".join(part for part in (out_text, err_text) if part)
        return False, combined or f"agy exited with code {proc.returncode}"

    return True, out_text or "(no output)"


async def scan_project_for_proposal(project_dir: Path) -> dict[str, object] | None:
    """Inspect a project read-only and return one concrete improvement proposal, if any."""
    if not project_dir.is_dir():
        return None

    prompt = (
        f"Inspect the project in `{project_dir}` without modifying any files.\n"
        "Find at most ONE concrete, high-value improvement (a bug, missing test, "
        "broken conversion step, or security/checkout gap). If nothing stands out, "
        "set has_proposal to false.\n"
        f"{STYLE_GUARD}"
    )

    proc = await asyncio.create_subprocess_exec(
        "agy",
        "-p",
        prompt,
        "--mode",
        "plan",
        "--sandbox",
        "--output-format",
        "json",
        "--json-schema",
        PROPOSAL_SCHEMA,
        "--add-dir",
        str(project_dir),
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
