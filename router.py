"""Auto-detect target project and pipeline mode from specs, AGENTS.md/CLAUDE.md, and Cephalo."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

SPEC_FILES = ("AGENTS.md", "CLAUDE.md", "README.md", "DEMAND.md", "pyproject.toml", "package.json")

STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "could",
    "do", "does", "for", "from", "get", "have", "how", "i", "if", "in", "into",
    "is", "it", "its", "make", "me", "more", "my", "new", "not", "of", "on",
    "or", "our", "out", "should", "so", "some", "that", "the", "their", "them",
    "then", "there", "these", "this", "to", "up", "use", "using", "want", "way",
    "we", "what", "when", "where", "which", "with", "work", "without", "you", "your",
}

PRODUCT_INTENT_PHRASES = (
    "validate demand",
    "paid product",
    "monetize",
    "pricing",
    "make money",
    "business model",
    "saas",
    "sell this",
    "revenue",
    "profit",
    "landing page",
    "pre-order",
)


@dataclass(frozen=True)
class IdeaRoute:
    pipeline: str
    task: str
    project_dir: Path | None
    reason: str
    effort: str = ""


def _tokenize(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]{3,}", text.lower())
    return {w for w in words if w not in STOP_WORDS}


def _read_project_fingerprint(project_dir: Path) -> str:
    chunks = [project_dir.name.replace("-", " ").replace("_", " ")]
    for filename in SPEC_FILES:
        path = project_dir / filename
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:40]
            chunks.append("\n".join(lines))
        except OSError:
            continue
    return "\n".join(chunks)


def _cephalo_project_hints(query: str, projects_root: Path) -> dict[Path, int]:
    """Query Cephalo if installed and map mentioned project paths to boost scores."""
    if not shutil.which("cephalo"):
        return {}
    try:
        proc = subprocess.run(
            ["cephalo", "search", query[:160], "--json"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {}
        data = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}

    boosts: dict[Path, int] = {}
    results = data.get("results", []) if isinstance(data, dict) else []
    root_str = str(projects_root)
    for item in results:
        content = str(item.get("content", ""))
        if root_str not in content:
            continue
        for child in projects_root.iterdir():
            if child.is_dir() and str(child) in content:
                boosts[child] = boosts.get(child, 0) + 3
    return boosts


def detect_idea_route(
    raw_text: str,
    projects_root: Path,
    use_cephalo: bool = True,
) -> IdeaRoute:
    """Infer pipeline ('feature' vs 'product'), effort, and existing project directory."""
    text = raw_text.strip()
    explicit_pipeline: str | None = None
    effort = ""

    while True:
        lowered = text.lower()
        if lowered.startswith("!product "):
            explicit_pipeline = "product"
            text = text[len("!product ") :].strip()
        elif text.startswith("$ "):
            explicit_pipeline = "product"
            text = text[2:].strip()
        elif lowered.startswith("!fast "):
            effort = "low"
            text = text[len("!fast ") :].strip()
        elif lowered.startswith("!deep "):
            effort = "high"
            text = text[len("!deep ") :].strip()
        else:
            break

    if ":" in text:
        prefix, rest = text.split(":", 1)
        candidate_name = prefix.strip()
        if candidate_name and "/" not in candidate_name and "\\" not in candidate_name:
            candidate = projects_root / candidate_name
            if candidate.is_dir():
                pipeline = explicit_pipeline or "feature"
                return IdeaRoute(
                    pipeline=pipeline,
                    task=rest.strip() or text,
                    project_dir=candidate,
                    reason=f"explicit project prefix `{candidate_name}`",
                    effort=effort,
                )

    matched_dir: Path | None = None
    match_reason = "new project folder"

    if projects_root.is_dir():
        query_tokens = _tokenize(text)
        cephalo_boosts = _cephalo_project_hints(text, projects_root) if use_cephalo else {}

        best_score = 0
        for child in sorted(projects_root.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            name_tokens = _tokenize(child.name.replace("-", " ").replace("_", " "))
            spec_tokens = _tokenize(_read_project_fingerprint(child))

            name_hits = len(query_tokens & name_tokens)
            spec_hits = len(query_tokens & spec_tokens)
            score = name_hits * 4 + spec_hits + cephalo_boosts.get(child, 0)

            if score > best_score:
                best_score = score
                matched_dir = child

        if best_score < 2:
            matched_dir = None
        elif matched_dir is not None:
            match_reason = f"matched specs/memory for `{matched_dir.name}` (score={best_score})"

    if explicit_pipeline is not None:
        pipeline = explicit_pipeline
    elif any(phrase in text.lower() for phrase in PRODUCT_INTENT_PHRASES):
        pipeline = "product"
    else:
        pipeline = "feature"

    return IdeaRoute(
        pipeline=pipeline,
        task=text,
        project_dir=matched_dir,
        reason=match_reason,
        effort=effort,
    )
