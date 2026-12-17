#!/usr/bin/env python3
"""Local CLI for Anvil: inspect the queue, test idea routing, run a zero-config demo, and check setup."""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import db as db_mod
import router as router_mod
import runner as runner_mod

REQUIRED_ENV_KEYS = (
    "DISCORD_BOT_TOKEN",
    "IDEAS_CHANNEL_ID",
    "WORK_LOG_CHANNEL_ID",
    "APPROVALS_CHANNEL_ID",
    "PROPOSALS_CHANNEL_ID",
    "PROGRESS_CHANNEL_ID",
    "OWNER_USER_ID",
)


def stage_progress_bar(pipeline: str, stage: str) -> str:
    """Render a compact stage progress bar like [■□] 1/2 or [■■□□] 2/4."""
    stages = db_mod.PIPELINES.get(pipeline, db_mod.PIPELINES["feature"])
    total = len(stages)
    idx = stages.index(stage) + 1 if stage in stages else 1
    filled = "■" * idx + "□" * (total - idx)
    return f"[{filled}] {idx}/{total}"


def _truncate(text: str, width: int = 48) -> str:
    clean = " ".join(text.split())
    if len(clean) <= width:
        return clean
    return clean[: width - 1] + "…"


def _to_jsonable(obj: object) -> object:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        data = dataclasses.asdict(obj)
        return _to_jsonable(data)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    return obj


def _emit(payload: object, as_json: bool) -> None:
    if as_json:
        print(json.dumps(_to_jsonable(payload), indent=2))


def _validate_project_name(name: str, projects_root: Path) -> Path:
    if not name or name.startswith(".") or "/" in name or "\\" in name or ".." in name:
        raise ValueError(f"Invalid project name: {name!r}")
    root_resolved = projects_root.resolve()
    candidate = (root_resolved / name).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"Project path escapes PROJECTS_ROOT: {name!r}") from exc
    if candidate == root_resolved:
        raise ValueError(f"Invalid project name: {name!r}")
    return candidate


def _load_dotenv(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def _print_jobs_table(jobs: list[db_mod.Job]) -> None:
    if not jobs:
        print("  (no jobs)")
        return
    print(f"  {'ID':<4} {'STATUS':<18} {'PROGRESS':<11} {'STAGE':<8} {'PROJECT':<18} IDEA")
    print("  " + "-" * 84)
    for job in jobs:
        proj = Path(job.work_dir).name if job.work_dir else "-"
        bar = stage_progress_bar(job.pipeline, job.stage)
        print(
            f"  #{job.id:<3} {job.status:<18} {bar:<11} {job.stage:<8} "
            f"{_truncate(proj, 18):<18} {_truncate(job.idea, 40)}"
        )


def cmd_demo(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="anvil-demo-") as tmp:
        root = Path(tmp)
        projects_root = root / "projects"
        (projects_root / "billing-api").mkdir(parents=True)
        (projects_root / "billing-api" / "README.md").write_text(
            "# billing-api\nStripe invoicing, webhooks, and subscription billing service.\n",
            encoding="utf-8",
        )
        (projects_root / "web-dashboard").mkdir(parents=True)
        (projects_root / "web-dashboard" / "README.md").write_text(
            "# web-dashboard\nReact analytics dashboard and customer portal.\n",
            encoding="utf-8",
        )

        demo_db = db_mod.QueueDB(root / "demo-queue.db")

        sample_prompts = [
            "fix stripe webhook signature check in billing-api",
            "$ launch a paid team analytics add-on for web-dashboard",
            "build a brand new cli tool for database backups",
        ]
        routes = [
            router_mod.detect_idea_route(p, projects_root, use_cephalo=False)
            for p in sample_prompts
        ]

        job = demo_db.enqueue(
            routes[0].task,
            str(routes[0].project_dir),
            pipeline=routes[0].pipeline,
        )
        claimed = demo_db.claim_next_queued()
        assert claimed is not None
        demo_db.mark_awaiting_approval(
            claimed.id,
            "Verified webhook HMAC signature and added unit tests (4/4 passing).",
        )
        approved_job = demo_db.approve(claimed.id)
        assert approved_job is not None

        prop = demo_db.create_proposal(
            project_dir=str(projects_root / "billing-api"),
            title="Add idempotency key check on invoice retry",
            rationale="Prevents duplicate charges when Stripe retries webhook delivery.",
            proposed_change="Store processed event IDs in SQLite before issuing refunds.",
            category="bugfix",
        )
        prop_res = demo_db.approve_proposal(prop.id)
        counts = demo_db.status_counts()
        recent = demo_db.list_jobs(limit=5)

        if args.json:
            _emit(
                {
                    "routes": [
                        {
                            "prompt": p,
                            "pipeline": r.pipeline,
                            "project": r.project_dir.name if r.project_dir else None,
                            "needs_confirmation": r.needs_confirmation,
                            "suggested_slug": r.suggested_slug,
                            "reason": r.reason,
                        }
                        for p, r in zip(sample_prompts, routes)
                    ],
                    "counts": counts,
                    "jobs": recent,
                    "approved_proposal": prop_res[0] if prop_res else None,
                },
                True,
            )
            return 0

        print("ANVIL DEMO · zero-config local walkthrough (temp workspace, no Discord needed)")
        print("=" * 86)
        print("1. IDEA ROUTING (auto-detects project & pipeline)")
        for prompt, route in zip(sample_prompts, routes):
            target = route.project_dir.name if route.project_dir else f"(confirm -> {route.suggested_slug})"
            print(f"  • {prompt!r}")
            print(f"    -> mode={route.pipeline}  target={target}  ({route.reason})")

        print("\n2. QUEUE & STAGE APPROVAL")
        _print_jobs_table(recent)

        print("\n3. AUTONOMOUS PROPOSAL -> ITERATE JOB")
        print(f"  • Proposal #{prop.id} [{prop.category}] {prop.title} -> approved (queued Job #{prop_res[1].id})")
        print(f"  • Counts: queued={counts['queued']} awaiting_approval={counts['awaiting_approval']} done={counts['done']}")

        print("\nTry it on your own workspace:")
        print("  python3 cli.py status")
        print("  python3 cli.py route \"add rate limiting to billing-api\"")
        print("  python3 cli.py doctor")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    qdb = db_mod.QueueDB(args.db)
    counts = qdb.status_counts()
    jobs = qdb.list_jobs(limit=10)
    if args.json:
        _emit({"counts": counts, "recent_jobs": jobs}, True)
        return 0
    print(f"ANVIL QUEUE · {args.db}")
    print(
        f"  queued={counts['queued']}  running={counts['running']}  "
        f"awaiting_project={counts['awaiting_project']}  awaiting_approval={counts['awaiting_approval']}  "
        f"done={counts['done']}  failed={counts['failed']}  pending_proposals={counts['pending_proposals']}"
    )
    print()
    _print_jobs_table(jobs)
    return 0


def cmd_jobs(args: argparse.Namespace) -> int:
    if args.limit <= 0:
        print("--limit must be a positive integer.", file=sys.stderr)
        return 1
    qdb = db_mod.QueueDB(args.db)
    jobs = qdb.list_jobs(status=args.status, limit=args.limit)
    if args.json:
        _emit(jobs, True)
        return 0
    _print_jobs_table(jobs)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    qdb = db_mod.QueueDB(args.db)
    job = qdb.get(args.job_id)
    if job is None:
        print(f"Job #{args.job_id} not found.", file=sys.stderr)
        return 1
    if args.json:
        _emit(job, True)
        return 0
    bar = stage_progress_bar(job.pipeline, job.stage)
    print(f"Job #{job.id} [{job.status}] {bar} stage={job.stage} pipeline={job.pipeline}")
    print(f"  Project:  {job.work_dir or '(unassigned)'}")
    print(f"  Created:  {job.created_at}")
    print(f"  Updated:  {job.updated_at}")
    print(f"  Idea:     {job.idea}")
    if job.last_output:
        print(f"  Output:\n{job.last_output}")
    return 0


def cmd_proposals(args: argparse.Namespace) -> int:
    if args.limit <= 0:
        print("--limit must be a positive integer.", file=sys.stderr)
        return 1
    qdb = db_mod.QueueDB(args.db)
    props = qdb.list_proposals(status=args.status, limit=args.limit)
    if args.json:
        _emit(props, True)
        return 0
    if not props:
        print("  (no proposals)")
        return 0
    print(f"  {'ID':<4} {'STATUS':<10} {'CATEGORY':<12} {'PROJECT':<18} TITLE")
    print("  " + "-" * 80)
    for p in props:
        proj = Path(p.project_dir).name if p.project_dir else "-"
        print(f"  #{p.id:<3} {p.status:<10} {p.category:<12} {_truncate(proj, 18):<18} {_truncate(p.title, 36)}")
    return 0


def cmd_route(args: argparse.Namespace) -> int:
    idea = " ".join(args.idea).strip()
    if not idea:
        print("Idea text cannot be empty.", file=sys.stderr)
        return 1
    route = router_mod.detect_idea_route(idea, args.projects_root, use_cephalo=False)
    if args.json:
        _emit(route, True)
        return 0
    print(f"Idea:       {route.task}")
    print(f"Pipeline:   {route.pipeline}" + (f" (effort={route.effort})" if route.effort else ""))
    print(f"Project:    {route.project_dir}" if route.project_dir else f"Project:    (needs confirmation -> {route.suggested_slug})")
    print(f"Reason:     {route.reason}")
    if route.candidates:
        print(f"Candidates: {', '.join(route.candidates)}")
    return 0


def cmd_enqueue(args: argparse.Namespace) -> int:
    idea = " ".join(args.idea).strip()
    if not idea:
        print("Idea text cannot be empty.", file=sys.stderr)
        return 1
    qdb = db_mod.QueueDB(args.db)
    route = router_mod.detect_idea_route(idea, args.projects_root, use_cephalo=False)
    pipeline = args.pipeline or route.pipeline

    if args.project:
        try:
            project_dir = _validate_project_name(args.project, args.projects_root)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        job = qdb.enqueue(route.task, str(project_dir), pipeline=pipeline, effort=route.effort)
    elif route.project_dir is not None and not route.needs_confirmation:
        job = qdb.enqueue(route.task, str(route.project_dir), pipeline=pipeline, effort=route.effort)
    else:
        job = qdb.enqueue(
            route.task,
            "",
            pipeline=pipeline,
            status="awaiting_project",
            effort=route.effort,
        )

    if args.json:
        _emit(job, True)
        return 0
    print(f"Enqueued Job #{job.id} [{job.status}] pipeline={job.pipeline} stage={job.stage}")
    print(f"  Project: {job.work_dir or f'(awaiting_project; suggested={route.suggested_slug})'}")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    qdb = db_mod.QueueDB(args.db)
    job = qdb.approve(args.job_id)
    if job is None:
        print(f"Job #{args.job_id} not found or not awaiting_approval.", file=sys.stderr)
        return 1
    if args.json:
        _emit(job, True)
        return 0
    print(f"Approved Job #{job.id} -> status={job.status} stage={job.stage}")
    return 0


def cmd_reject(args: argparse.Namespace) -> int:
    qdb = db_mod.QueueDB(args.db)
    job = qdb.reject(args.job_id, args.reason)
    if job is None:
        print(f"Job #{args.job_id} not found or not awaiting_approval.", file=sys.stderr)
        return 1
    if args.json:
        _emit(job, True)
        return 0
    print(f"Rejected Job #{job.id} -> status={job.status}")
    return 0


def cmd_approve_proposal(args: argparse.Namespace) -> int:
    qdb = db_mod.QueueDB(args.db)
    res = qdb.approve_proposal(args.proposal_id)
    if res is None:
        print(f"Proposal #{args.proposal_id} not found or not pending.", file=sys.stderr)
        return 1
    prop, job = res
    if args.json:
        _emit({"proposal": prop, "job": job}, True)
        return 0
    print(f"Approved Proposal #{prop.id} -> queued Job #{job.id} ({job.stage})")
    return 0


def cmd_reject_proposal(args: argparse.Namespace) -> int:
    qdb = db_mod.QueueDB(args.db)
    prop = qdb.reject_proposal(args.proposal_id)
    if prop is None:
        print(f"Proposal #{args.proposal_id} not found or not pending.", file=sys.stderr)
        return 1
    if args.json:
        _emit(prop, True)
        return 0
    print(f"Rejected Proposal #{prop.id}")
    return 0


def _execute_job_stage(
    qdb: db_mod.QueueDB,
    job: db_mod.Job,
    *,
    harness: str,
    custom_cmd: str,
    dry_run: bool,
    auto_approve: bool,
    as_json: bool,
    already_claimed: bool = False,
) -> int:
    if not job.work_dir:
        msg = f"Job #{job.id} has no assigned project directory (status={job.status})."
        if already_claimed:
            qdb.mark_failed(job.id, msg)
        print(msg, file=sys.stderr)
        return 1

    work_dir = Path(job.work_dir)
    prompt = runner_mod.build_stage_prompt(job)

    try:
        cmd = runner_mod.build_stage_command(
            harness,
            prompt,
            work_dir,
            custom_cmd=custom_cmd,
            conversation_id=job.conversation_id or "",
            effort=job.effort,
        )
    except ValueError as exc:
        if already_claimed:
            qdb.mark_failed(job.id, str(exc))
        print(str(exc), file=sys.stderr)
        return 1

    if dry_run:
        if as_json:
            _emit(
                {
                    "job_id": job.id,
                    "stage": job.stage,
                    "work_dir": str(work_dir),
                    "harness": harness,
                    "command": cmd,
                },
                True,
            )
        else:
            print(shlex.join(cmd))
        return 0

    claimed = job if already_claimed else qdb.claim_job(job.id)
    if claimed is None:
        print(f"Job #{job.id} is not queued (status={job.status}).", file=sys.stderr)
        return 1

    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            cmd,
            cwd=str(work_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        qdb.mark_failed(claimed.id, str(exc))
        print(str(exc), file=sys.stderr)
        return 1

    out_lines: list[str] = []
    captured_conv_id = claimed.conversation_id or ""
    final_stream_text = ""
    is_stream_json = "--output-format" in cmd and "stream-json" in cmd

    try:
        if proc.stdout is not None:
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                out_lines.append(line)
                if is_stream_json:
                    conv_id, live_status, final_text = runner_mod.parse_stream_json_line(line)
                    if conv_id:
                        captured_conv_id = conv_id
                    if final_text:
                        final_stream_text = final_text
                        if not as_json:
                            print(final_text, flush=True)
                    elif live_status and not as_json:
                        print(live_status, flush=True)
                elif not as_json:
                    print(line, flush=True)

        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        qdb.mark_failed(claimed.id, "Interrupted by user (SIGINT)")
        print(f"Job #{claimed.id} interrupted.", file=sys.stderr)
        return 130
    if captured_conv_id and captured_conv_id != (claimed.conversation_id or ""):
        qdb.set_conversation_id(claimed.id, captured_conv_id)

    out_text = final_stream_text or "\n".join(out_lines).strip()
    if proc.returncode != 0:
        err_msg = out_text or f"{cmd[0]} exited with code {proc.returncode}"
        qdb.mark_failed(claimed.id, err_msg)
        if as_json:
            _emit(qdb.get(claimed.id), True)
        else:
            print(f"Job #{claimed.id} failed (exit={proc.returncode}).", file=sys.stderr)
        return proc.returncode or 1

    qdb.mark_awaiting_approval(claimed.id, out_text or "(no output)")
    if auto_approve:
        approved = qdb.approve(claimed.id)
        if as_json:
            _emit(approved or qdb.get(claimed.id), True)
        elif approved is not None:
            print(f"Job #{claimed.id} stage '{claimed.stage}' finished -> auto-approved (status={approved.status}, stage={approved.stage})")
        return 0

    if as_json:
        _emit(qdb.get(claimed.id), True)
    else:
        print(f"Job #{claimed.id} stage '{claimed.stage}' finished -> awaiting_approval (run: python3 cli.py approve {claimed.id})")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    if args.job_id is not None and args.job_id_flag is not None and args.job_id != args.job_id_flag:
        print("Conflicting job IDs provided via positional argument and --job-id.", file=sys.stderr)
        return 1
    target_job_id = args.job_id if args.job_id is not None else args.job_id_flag

    mode_count = int(target_job_id is not None) + int(bool(args.once)) + int(bool(args.watch))
    if mode_count != 1:
        print("Specify exactly one of <job_id>/--job-id, --once, or --watch.", file=sys.stderr)
        return 1
    if not math.isfinite(args.poll_interval) or args.poll_interval <= 0:
        print("--poll-interval must be a finite number > 0.", file=sys.stderr)
        return 1
    if args.max_jobs < 0:
        print("--max-jobs must be >= 0.", file=sys.stderr)
        return 1

    qdb = db_mod.QueueDB(args.db)
    env_vals = _load_dotenv(Path(__file__).resolve().parent / ".env")
    harness = (
        args.harness
        or os.getenv("AGENT_HARNESS")
        or env_vals.get("AGENT_HARNESS")
        or "agy"
    )
    custom_cmd = os.getenv("AGENT_CMD") or env_vals.get("AGENT_CMD") or ""

    if target_job_id is not None:
        job = qdb.get(target_job_id)
        if job is None:
            print(f"Job #{target_job_id} not found.", file=sys.stderr)
            return 1
        return _execute_job_stage(
            qdb,
            job,
            harness=harness,
            custom_cmd=custom_cmd,
            dry_run=args.dry_run,
            auto_approve=args.auto_approve,
            as_json=args.json,
            already_claimed=False,
        )

    if args.once:
        if args.dry_run:
            queued = qdb.list_jobs(status="queued", limit=1)
            if not queued:
                if args.json:
                    _emit({"ran": False, "job": None}, True)
                else:
                    print("No queued jobs.")
                return 0
            return _execute_job_stage(
                qdb,
                queued[0],
                harness=harness,
                custom_cmd=custom_cmd,
                dry_run=True,
                auto_approve=args.auto_approve,
                as_json=args.json,
                already_claimed=False,
            )
        claimed = qdb.claim_next_queued()
        if claimed is None:
            if args.json:
                _emit({"ran": False, "job": None}, True)
            else:
                print("No queued jobs.")
            return 0
        return _execute_job_stage(
            qdb,
            claimed,
            harness=harness,
            custom_cmd=custom_cmd,
            dry_run=False,
            auto_approve=args.auto_approve,
            as_json=args.json,
            already_claimed=True,
        )

    if args.dry_run:
        print("--dry-run cannot be combined with --watch.", file=sys.stderr)
        return 1

    executed = 0
    while args.max_jobs == 0 or executed < args.max_jobs:
        claimed = qdb.claim_next_queued()
        if claimed is None:
            try:
                time.sleep(args.poll_interval)
            except KeyboardInterrupt:
                return 0
            continue
        rc = _execute_job_stage(
            qdb,
            claimed,
            harness=harness,
            custom_cmd=custom_cmd,
            dry_run=False,
            auto_approve=args.auto_approve,
            as_json=args.json,
            already_claimed=True,
        )
        executed += 1
        if rc == 130:
            return 130
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    repo_dir = Path(__file__).resolve().parent
    env_path = repo_dir / ".env"
    env_vals = _load_dotenv(env_path)
    missing_keys = [k for k in REQUIRED_ENV_KEYS if not (os.getenv(k) or env_vals.get(k))]

    harness = os.getenv("AGENT_HARNESS") or env_vals.get("AGENT_HARNESS") or "agy"
    harness_bin = shutil.which(harness) if harness != "custom" else "custom"

    projects_root = args.projects_root
    project_count = len(router_mod.list_project_summaries(projects_root, limit=100)) if projects_root.is_dir() else 0

    qdb = db_mod.QueueDB(args.db)
    counts = qdb.status_counts()

    report = {
        "env_file_present": env_path.is_file(),
        "missing_env_keys": missing_keys,
        "projects_root": str(projects_root),
        "projects_root_exists": projects_root.is_dir(),
        "project_count": project_count,
        "db_path": str(args.db),
        "db_counts": counts,
        "agent_harness": harness,
        "agent_harness_available": bool(harness_bin),
    }
    if args.json:
        _emit(report, True)
        return 0

    print("ANVIL DOCTOR")
    print(f"  .env file:      {'present' if env_path.is_file() else 'missing'} ({env_path})")
    print(f"  Discord config: {'all keys set' if not missing_keys else 'missing: ' + ', '.join(missing_keys)}")
    print(f"  Projects root:  {projects_root} ({'exists' if projects_root.is_dir() else 'missing'}, {project_count} projects)")
    print(f"  Queue DB:       {args.db} (queued={counts['queued']}, awaiting_approval={counts['awaiting_approval']})")
    print(f"  Agent harness:  {harness} ({'found' if harness_bin else 'NOT FOUND in PATH'})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    default_db = Path(__file__).resolve().parent / "queue.db"
    default_root = runner_mod.resolve_projects_root(os.getenv("PROJECTS_ROOT"))

    ap = argparse.ArgumentParser(prog="anvil", description="Anvil local queue, routing, and demo CLI.")
    ap.add_argument("--db", type=Path, default=default_db, help="Path to SQLite queue.db")
    ap.add_argument("--projects-root", type=Path, default=default_root, help="Root folder containing projects")
    ap.add_argument("--json", action="store_true", help="Print machine-readable JSON output")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--projects-root", type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", parents=[common], help="Run a zero-config local walkthrough in a temporary workspace").set_defaults(func=cmd_demo)
    sub.add_parser("status", parents=[common], help="Show queue counts and recent jobs").set_defaults(func=cmd_status)

    p_jobs = sub.add_parser("jobs", parents=[common], help="List jobs")
    p_jobs.add_argument("--status", default=None, help="Filter by job status")
    p_jobs.add_argument("--limit", type=int, default=20, help="Max jobs to show")
    p_jobs.set_defaults(func=cmd_jobs)

    p_show = sub.add_parser("show", parents=[common], help="Show full details for a job")
    p_show.add_argument("job_id", type=int)
    p_show.set_defaults(func=cmd_show)

    p_props = sub.add_parser("proposals", parents=[common], help="List proposals")
    p_props.add_argument("--status", default=None, help="Filter by proposal status")
    p_props.add_argument("--limit", type=int, default=20, help="Max proposals to show")
    p_props.set_defaults(func=cmd_proposals)

    p_route = sub.add_parser("route", parents=[common], help="Dry-run idea routing without queuing")
    p_route.add_argument("idea", nargs="+", help="Idea text")
    p_route.set_defaults(func=cmd_route)

    p_enq = sub.add_parser("enqueue", parents=[common], help="Route and enqueue an idea locally")
    p_enq.add_argument("idea", nargs="+", help="Idea text")
    p_enq.add_argument("--project", default=None, help="Explicit project folder name inside PROJECTS_ROOT")
    p_enq.add_argument("--pipeline", choices=("feature", "product"), default=None, help="Override pipeline mode")
    p_enq.set_defaults(func=cmd_enqueue)

    p_app = sub.add_parser("approve", parents=[common], help="Approve an awaiting_approval job")
    p_app.add_argument("job_id", type=int)
    p_app.set_defaults(func=cmd_approve)

    p_rej = sub.add_parser("reject", parents=[common], help="Reject a job")
    p_rej.add_argument("job_id", type=int)
    p_rej.add_argument("--reason", default="", help="Optional rejection reason")
    p_rej.set_defaults(func=cmd_reject)

    p_ap = sub.add_parser("approve-proposal", parents=[common], help="Approve a pending proposal")
    p_ap.add_argument("proposal_id", type=int)
    p_ap.set_defaults(func=cmd_approve_proposal)

    p_rp = sub.add_parser("reject-proposal", parents=[common], help="Reject a pending proposal")
    p_rp.add_argument("proposal_id", type=int)
    p_rp.set_defaults(func=cmd_reject_proposal)

    p_run = sub.add_parser("run", aliases=["worker"], parents=[common], help="Execute queued jobs locally without Discord")
    p_run.add_argument("job_id", nargs="?", type=int, default=None, help="Specific queued job ID to execute")
    p_run.add_argument("--job-id", dest="job_id_flag", type=int, default=None, help="Specific queued job ID to execute")
    p_run.add_argument("--once", action="store_true", help="Claim and execute the next queued job, then exit")
    p_run.add_argument("--watch", action="store_true", help="Continuously poll and execute queued jobs until interrupted")
    p_run.add_argument("--poll-interval", type=float, default=2.0, help="Seconds between queue polls in --watch mode")
    p_run.add_argument("--max-jobs", type=int, default=0, help="Max job stages to run in --watch mode (0 = unlimited)")
    p_run.add_argument("--auto-approve", action="store_true", help="Automatically approve each succeeded stage to advance or complete the job")
    p_run.add_argument("--harness", default=None, help="Override AGENT_HARNESS (agy, claude, codex, custom)")
    p_run.add_argument("--dry-run", action="store_true", help="Print the resolved command without running or modifying the queue")
    p_run.set_defaults(func=cmd_run)

    sub.add_parser("doctor", parents=[common], help="Check .env, PROJECTS_ROOT, queue.db, and agent harness").set_defaults(func=cmd_doctor)
    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (sqlite3.Error, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
