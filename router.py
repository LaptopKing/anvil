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
    explicit_new: bool = False
    needs_confirmation: bool = False
    suggested_slug: str = ""
    candidates: tuple[str, ...] = ()


def slugify_project_name(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len].strip("-") or "anvil-idea"


def _is_contained_dir(candidate: Path, root_resolved: Path) -> bool:
    if not candidate.is_dir():
        return False
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    if resolved == root_resolved:
        return False
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        return False
    return True


def list_project_summaries(projects_root: Path, limit: int = 25) -> list[tuple[str, str]]:
    """Return [(project_name, short_summary), ...] for non-hidden dirs in projects_root."""
    if not projects_root.is_dir():
        return []
    root_resolved = projects_root.resolve()
    summaries: list[tuple[str, str]] = []
    for child in sorted(projects_root.iterdir()):
        if child.name.startswith(".") or not _is_contained_dir(child, root_resolved):
            continue
        snippet = ""
        for filename in SPEC_FILES:
            path = child / filename
            if not path.is_file():
                continue
            try:
                lines = [
                    ln.strip()
                    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()[:10]
                    if ln.strip()
                ]
                if lines:
                    snippet = " ".join(lines)[:200]
                    break
            except OSError:
                continue
        summaries.append((child.name, snippet or "(no spec file)"))
        if len(summaries) >= limit:
            break
    return summaries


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
    clean_query = query.lstrip("-").strip()[:160]
    if not clean_query or not projects_root.is_dir() or not shutil.which("cephalo"):
        return {}
    try:
        proc = subprocess.run(
            ["cephalo", "search", clean_query, "--json"],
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
    root_resolved = projects_root.resolve()
    root_str = str(projects_root)
    try:
        children = [
            child
            for child in projects_root.iterdir()
            if not child.name.startswith(".") and _is_contained_dir(child, root_resolved)
        ]
    except OSError:
        return {}
    for item in results:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content", ""))
        if root_str not in content:
            continue
        for child in children:
            if str(child) in content:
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
    explicit_new = False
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
        elif lowered.startswith("!new "):
            explicit_new = True
            text = text[len("!new ") :].strip()
        else:
            break

    def _pick_pipeline(body: str) -> str:
        if explicit_pipeline is not None:
            return explicit_pipeline
        if any(phrase in body.lower() for phrase in PRODUCT_INTENT_PHRASES):
            return "product"
        return "feature"

    if explicit_new:
        if ":" in text:
            name_part, rest = text.split(":", 1)
            candidate_name = name_part.strip()
            task = rest.strip() or text
            slug = slugify_project_name(candidate_name)
        else:
            task = text
            slug = slugify_project_name(text)
        return IdeaRoute(
            pipeline=_pick_pipeline(task),
            task=task,
            project_dir=projects_root / slug,
            reason=f"explicit `!new` project `{slug}`",
            effort=effort,
            explicit_new=True,
            needs_confirmation=False,
            suggested_slug=slug,
        )

    root_resolved = projects_root.resolve() if projects_root.is_dir() else projects_root

    if ":" in text:
        prefix, rest = text.split(":", 1)
        candidate_name = prefix.strip()
        if (
            candidate_name
            and candidate_name not in (".", "..")
            and not candidate_name.startswith(".")
            and "/" not in candidate_name
            and "\\" not in candidate_name
        ):
            candidate = projects_root / candidate_name
            if _is_contained_dir(candidate, root_resolved):
                task = rest.strip() or text
                return IdeaRoute(
                    pipeline=explicit_pipeline or "feature",
                    task=task,
                    project_dir=candidate,
                    reason=f"explicit project prefix `{candidate_name}`",
                    effort=effort,
                    suggested_slug=candidate_name,
                )
            if not candidate.is_symlink() and re.fullmatch(r"[a-zA-Z0-9._-]+", candidate_name):
                task = rest.strip() or text
                slug = slugify_project_name(candidate_name)
                return IdeaRoute(
                    pipeline=_pick_pipeline(task),
                    task=task,
                    project_dir=None,
                    reason=f"project `{candidate_name}` does not exist in `{projects_root}`",
                    effort=effort,
                    needs_confirmation=True,
                    suggested_slug=slug,
                )

    matched_dir: Path | None = None
    match_reason = "no clear existing project match"
    needs_confirmation = True
    ranked_names: list[str] = []

    if projects_root.is_dir():
        query_tokens = _tokenize(text)
        cephalo_boosts = _cephalo_project_hints(text, projects_root) if use_cephalo else {}

        scored: list[tuple[int, Path]] = []
        for child in sorted(projects_root.iterdir()):
            if child.name.startswith(".") or not _is_contained_dir(child, root_resolved):
                continue
            name_tokens = _tokenize(child.name.replace("-", " ").replace("_", " "))
            spec_tokens = _tokenize(_read_project_fingerprint(child))

            name_hits = len(query_tokens & name_tokens)
            spec_hits = len(query_tokens & spec_tokens)
            score = name_hits * 4 + spec_hits + cephalo_boosts.get(child, 0)
            scored.append((score, child))

        scored.sort(key=lambda item: (-item[0], item[1].name))
        ranked_names = [child.name for _, child in scored[:25]]

        best_score = scored[0][0] if scored else 0
        second_score = scored[1][0] if len(scored) > 1 else 0
        if best_score >= 2:
            matched_dir = scored[0][1]
            match_reason = f"matched specs/memory for `{matched_dir.name}` (score={best_score})"
            needs_confirmation = best_score < 4 or (second_score > 0 and best_score - second_score < 2)

    return IdeaRoute(
        pipeline=_pick_pipeline(text),
        task=text,
        project_dir=matched_dir,
        reason=match_reason,
        effort=effort,
        needs_confirmation=needs_confirmation,
        suggested_slug=slugify_project_name(text),
        candidates=tuple(ranked_names),
    )
