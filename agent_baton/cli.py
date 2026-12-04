"""Command-line interface for agent-baton (`baton`)."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from . import BatonError, GitError, __version__
from .board import Board, find_read_write_warnings, load_board, validate_board
from .git_ops import (
    GIT_SAFETY_ARGS,
    RepoPaths,
    commits_ahead,
    default_base_ref,
    dirty_files,
    discover_repo,
    ensure_has_commits,
    head_branch,
    is_ancestor,
    resolve_ref,
    validate_task_id,
)
from .init_cmd import init_repo
from .roster import (
    build_spawn_plan,
    check_roster,
    execute_spawn,
    init_roster,
    load_roster,
    operator_roster_path,
)
from .state import (
    check_task,
    claim_task,
    cleanup_tasks,
    discover_all_task_ids,
    inspect_task_state,
    pass_task,
    read_report,
    recover_task,
    release_task,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="baton",
        description=(
            "Zero-dependency task locking, worktree isolation, and handoffs "
            "for parallel multi-agent coding."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"agent-baton {__version__}",
    )

    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    # init
    sub.add_parser(
        "init",
        help="Initialize baton instruction files, .gitignore, and .handoff/ (idempotent).",
    )

    # status
    p_status = sub.add_parser(
        "status",
        help="Show tasks, locks, partial claims, worktrees, and report states.",
    )
    p_status.add_argument(
        "--coordinator",
        action="store_true",
        help="Include COORDINATOR ONLY merge, recovery, and cleanup commands.",
    )
    p_status.add_argument("--base", default=None, help="Override base branch/ref (default from BOARD.md).")
    p_status.add_argument("--json", action="store_true", help="Output machine-readable JSON.")

    # check
    p_check = sub.add_parser(
        "check",
        help="Verify board disjointness (--board) or a task's clean branch ownership (<task-id>).",
    )
    p_check.add_argument("task_id", nargs="?", help="Task ID to verify branch/worktree cleanliness & file scope.")
    p_check.add_argument("--board", action="store_true", help="Validate .handoff/BOARD.md syntax, deps, and disjointness.")
    p_check.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow uncommitted/untracked files inside the worktree (mid-flight ownership check only).",
    )
    p_check.add_argument("--base", default=None, help="Override base branch/ref.")
    p_check.add_argument("--json", action="store_true", help="Output machine-readable JSON.")

    # claim (intentionally steal-free!)
    p_claim = sub.add_parser(
        "claim",
        help="Atomically claim a task into .worktrees/<task-id> (checks Depends On & ownership).",
    )
    p_claim.add_argument("task_id", help="Task ID from BOARD.md.")
    p_claim.add_argument("--agent", default="unknown", help="Agent label (e.g. claude, codex, gemini).")
    p_claim.add_argument("--model", default="unknown", help="Model label (e.g. opus, gpt, pro).")
    p_claim.add_argument("--resume", action="store_true", help="Resume a task currently in status: passed.")
    p_claim.add_argument("--base", default=None, help="Override base branch/ref.")

    # pass
    p_pass = sub.add_parser(
        "pass",
        help="Hand off a task mid-flight (writes status: passed report, releases lock, keeps worktree).",
    )
    p_pass.add_argument("task_id", help="Task ID currently held by this session.")
    p_pass.add_argument("--note", default=None, help="Handoff summary / next steps appended to report.")
    dirty_grp = p_pass.add_mutually_exclusive_group()
    dirty_grp.add_argument(
        "--commit-wip",
        action="store_true",
        help="Stage and commit uncommitted WIP in the worktree before passing.",
    )
    dirty_grp.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow passing with uncommitted changes left in the worktree (marks dirty: true).",
    )
    p_pass.add_argument("--base", default=None, help="Override base branch/ref.")

    # release
    p_release = sub.add_parser(
        "release",
        help="Mark a task complete (verifies clean tree + ownership, writes status: done, releases lock).",
    )
    p_release.add_argument("task_id", help="Task ID to mark done.")
    p_release.add_argument("--note", default=None, help="Completion summary appended to report.")
    p_release.add_argument("--base", default=None, help="Override base branch/ref.")

    # recover (coordinator-only)
    p_recover = sub.add_parser(
        "recover",
        help="Coordinator-only recovery for PARTIAL or abandoned ACTIVE locks.",
    )
    p_recover.add_argument("task_id", help="Task ID whose lock needs recovery.")
    p_recover.add_argument("--reason", required=True, help="Mandatory audit reason for recovery.")
    p_recover.add_argument(
        "--abandon",
        action="store_true",
        help="Confirm the previous session holding an ACTIVE lock is dead.",
    )
    p_recover.add_argument(
        "--force",
        action="store_true",
        help="Bypass the 30s live-claiming guard for a verified dead PARTIAL claim.",
    )
    p_recover.add_argument(
        "--reset",
        action="store_true",
        help="Reset task completely back to UNCLAIMED (refuses if WIP exists without --discard-wip).",
    )
    p_recover.add_argument(
        "--discard-wip",
        action="store_true",
        help="With --reset, permanently discard unmerged commits and uncommitted WIP.",
    )
    p_recover.add_argument("--base", default=None, help="Override base branch/ref.")

    # cleanup
    p_cleanup = sub.add_parser(
        "cleanup",
        help="Coordinator-only: remove merged, unlocked worktrees and branches (single task or all).",
        description="Coordinator-only cleanup of merged, unlocked worktrees and branches.",
    )
    p_cleanup.add_argument("task_id", nargs="?", default=None, help="Optional specific task ID to clean up.")
    p_cleanup.add_argument("--base", default=None, help="Override base branch/ref.")
    p_cleanup.add_argument("--force", action="store_true", help="Remove even if unmerged or dirty.")

    # roster
    p_roster = sub.add_parser(
        "roster",
        help="Inspect or verify machine-local operator CLI profiles (~/.config/agent-baton/roster.json).",
    )
    p_roster.add_argument("--check", action="store_true", help="Verify profile binaries, local --version, and verified_utc freshness (offline).")
    p_roster.add_argument("--init", action="store_true", help="Write starter roster.json from template if missing.")
    p_roster.add_argument("--force", action="store_true", help="With --init, overwrite an existing roster.json.")
    p_roster.add_argument("--roster", default=None, help="Read and list an alternate roster file.")
    p_roster.add_argument("--json", action="store_true", help="Output machine-readable JSON.")

    # spawn (coordinator-only)
    p_spawn = sub.add_parser(
        "spawn",
        help="Coordinator-only: launch a verified headless worker from roster.json into .handoff/logs/<id>.log.",
    )
    p_spawn.add_argument("task_id", help="Task ID from BOARD.md.")
    p_spawn.add_argument("--profile", required=True, help="Profile name from roster.json.")
    p_spawn.add_argument("--resume", action="store_true", help="Spawn a worker to resume a PASSED task.")
    prompt_grp = p_spawn.add_mutually_exclusive_group()
    prompt_grp.add_argument("--prompt", default=None, help="Optional extra coordinator instructions appended to worker prompt.")
    prompt_grp.add_argument("--prompt-file", default=None, help="Path to a file with extra coordinator instructions.")
    p_spawn.add_argument("--background", action="store_true", help="Launch detached in background and return immediately.")
    p_spawn.add_argument("--dry-run", action="store_true", help="Print resolved command, cwd, and log path without executing.")
    p_spawn.add_argument("--base", default=None, help="Override base branch/ref.")
    p_spawn.add_argument("--json", action="store_true", help="With --dry-run, output plan as JSON.")

    return parser


def _describe_base_drift(
    repo: RepoPaths,
    board: Optional[Board],
    effective_base: str,
    live_sha: str,
) -> Tuple[Optional[str], Optional[str]]:
    """Compare BOARD.md's optional `@ <sha>` hint against live base branch ref.

    Returns (info_note, warning).
    """
    if board is None or not board.base_commit_hint:
        return None, None
    hint = board.base_commit_hint
    try:
        hint_sha = resolve_ref(repo, hint)
    except GitError:
        return None, (
            f"BOARD.md base commit hint '{hint}' does not resolve to a valid commit in this repo."
        )
    if hint_sha == live_sha:
        return None, None
    try:
        if is_ancestor(repo, hint_sha, effective_base):
            ahead = commits_ahead(repo, hint_sha, effective_base)
            return f"+{ahead} commit(s) ahead of board hint {hint}", None
    except GitError:
        pass
    return None, (
        f"BOARD.md base commit hint '{hint}' ({hint_sha[:10]}) is NOT an ancestor of "
        f"'{effective_base}' ({live_sha[:10]}). Check for rebase/force-push or wrong base branch."
    )


def _cmd_init() -> int:
    repo = discover_repo()
    res = init_repo(repo)
    print(f"Initialized agent-baton in {res.main_root}")
    if res.created:
        print(f"  Created:   {', '.join(res.created)}")
    if res.updated:
        print(f"  Updated:   {', '.join(res.updated)}")
    if res.unchanged:
        print(f"  Unchanged: {', '.join(res.unchanged)}")
    for note in res.notes:
        print(f"  Note:      {note}")
    for warning in res.warnings:
        print(f"  WARNING: {warning}", file=sys.stderr)
    if res.created or res.updated:
        print(
            "Next: commit AGENTS.md, CLAUDE.md, GEMINI.md, and .gitignore so linked worktrees inherit them."
        )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    repo = discover_repo()
    ensure_has_commits(repo)
    board = load_board(repo.board_path) if repo.board_path.exists() else None
    effective_base = args.base or (board.base_branch if board else default_base_ref(repo))
    base_sha = resolve_ref(repo, effective_base)
    drift_note, drift_warning = _describe_base_drift(repo, board, effective_base, base_sha)
    main_dirty = dirty_files(repo.main_root)

    task_ids = discover_all_task_ids(repo, board)
    states = [
        inspect_task_state(
            repo,
            tid,
            effective_base,
            board.tasks_by_id.get(tid) if board else None,
        )
        for tid in task_ids
    ]

    if args.json:
        payload = {
            "main_root": str(repo.main_root),
            "handoff_dir": str(repo.handoff_dir),
            "base_ref": effective_base,
            "base_commit": base_sha,
            "board_base_hint": board.base_commit_hint if board else None,
            "base_drift_note": drift_note,
            "base_drift_warning": drift_warning,
            "board_present": board is not None,
            "main_dirty_files": main_dirty,
            "tasks": [s.to_dict() for s in states],
        }
        print(json.dumps(payload, indent=2))
        return 0

    drift_suffix = f"; {drift_note}" if drift_note else ""
    print(f"Repo: {repo.main_root} (base: {effective_base} @ {base_sha[:10]}{drift_suffix})")
    if drift_warning:
        print(f"WARNING: {drift_warning}")
    if main_dirty:
        print(
            f"WARNING: main checkout has {len(main_dirty)} dirty file(s): {', '.join(main_dirty)}"
        )
    if board is None:
        print("Board: .handoff/BOARD.md not found (protocol inactive).")
    if not states:
        print("No tasks, locks, or worktrees found.")
        return 0

    checked_out_branch = head_branch(repo.main_root) if args.coordinator else ""
    print("")
    for s in states:
        tag = "" if s.on_board else " [off-board]"
        detail_parts: List[str] = []
        if s.state == "ACTIVE" and s.lock:
            detail_parts.append(f"agent={s.lock.agent} model={s.lock.model} branch={s.lock.branch}")
            if s.dirty_worktree_files:
                detail_parts.append(f"dirty={len(s.dirty_worktree_files)}")
        elif s.state == "PARTIAL":
            age = f" age={s.lock_age_seconds:.0f}s" if s.lock_age_seconds is not None else ""
            if args.coordinator:
                detail_parts.append(
                    f"{s.partial_reason}{age} | [COORDINATOR ONLY] baton recover {s.task_id} --reason \"...\""
                )
            else:
                detail_parts.append(f"{s.partial_reason}{age} (awaiting coordinator recovery)")
        elif s.state == "PASSED" and s.report:
            sha = s.report.commit[:10] if s.report.commit else "unknown"
            dirty_flag = " dirty=true" if s.report.meta.get("dirty") == "true" else ""
            dur = f" duration={s.report.meta['duration']}" if s.report.meta.get("duration") else ""
            detail_parts.append(f"commit={sha}{dirty_flag}{dur} -> resume: baton claim {s.task_id} --resume")
        elif s.state == "DONE_UNMERGED" and s.report:
            sha = s.report.commit[:10] if s.report.commit else "unknown"
            dur = f" duration={s.report.meta['duration']}" if s.report.meta.get("duration") else ""
            if args.coordinator and not s.warnings and s.branch_exists:
                if checked_out_branch != effective_base.removeprefix("refs/heads/"):
                    detail_parts.append(f"commit={sha}{dur} (check out '{effective_base}' before merging)")
                else:
                    check = shlex.join(["baton", "check", s.task_id, "--base", effective_base])
                    merge = shlex.join([
                        "git", "-C", str(repo.main_root), "--no-pager", *GIT_SAFETY_ARGS,
                        "merge", "--no-ff", f"refs/heads/agent/{s.task_id}",
                    ])
                    cleanup = shlex.join(["baton", "cleanup", s.task_id, "--base", effective_base])
                    detail_parts.append(f"commit={sha}{dur} | [COORDINATOR ONLY] {check} && {merge} && {cleanup}")
            else:
                detail_parts.append(f"commit={sha}{dur} (awaiting coordinator merge)")
        elif s.state == "DONE_MERGED":
            if s.worktree_exists or s.branch_exists:
                if args.coordinator:
                    detail_parts.append(f"merged | [COORDINATOR ONLY] baton cleanup {s.task_id}")
                else:
                    detail_parts.append("merged (awaiting coordinator cleanup)")
            else:
                detail_parts.append("merged & cleaned")
        elif s.state == "BLOCKED":
            detail_parts.append("; ".join(s.blocked_reasons))
        else:
            detail_parts.append("ready to claim")

        detail_parts.extend(f"WARNING: {warning}" for warning in s.warnings)
        print(f"  {s.task_id:<12} {s.state:<14}{tag}  {' | '.join(detail_parts)}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    if not args.board and not args.task_id:
        raise BatonError("Specify either '--board' or a '<task-id>' to check.")
    if args.board and args.task_id:
        raise BatonError("Specify either '--board' or '<task-id>', not both.")

    repo = discover_repo()
    if args.board:
        board = load_board(repo.board_path)
        errors = validate_board(board)
        warnings = find_read_write_warnings(board)
        drift_note: Optional[str] = None
        effective_base = args.base or board.base_branch
        try:
            live_sha = resolve_ref(repo, effective_base)
            drift_note, drift_warning = _describe_base_drift(repo, board, effective_base, live_sha)
            if drift_warning:
                warnings.append(drift_warning)
        except GitError:
            pass

        if args.json:
            payload = {
                "ok": not errors,
                "board": board.to_dict(),
                "errors": errors,
                "warnings": warnings,
                "base_drift_note": drift_note,
            }
            print(json.dumps(payload, indent=2))
            return 0 if not errors else 1
        if errors:
            print("BOARD CHECK FAILED:", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
            for warn in warnings:
                print(f"  WARNING: {warn}", file=sys.stderr)
            return 1
        drift_suffix = f"; {drift_note}" if drift_note else ""
        print(
            f"BOARD OK: {len(board.tasks)} task(s) validated "
            f"(base branch: {effective_base}{drift_suffix}; all concurrent ownership disjoint)."
        )
        for warn in warnings:
            print(f"  WARNING: {warn}", file=sys.stderr)
        return 0

    res = check_task(repo, args.task_id, base_ref=args.base, allow_dirty=args.allow_dirty)
    if args.json:
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.ok else 1

    if res.main_dirty_other:
        print(
            f"WARNING: main checkout has unrelated dirty file(s): {', '.join(res.main_dirty_other)}",
            file=sys.stderr,
        )
    if not res.ok:
        print(f"CHECK FAILED for '{res.task_id}':", file=sys.stderr)
        for path in res.out_of_scope_files:
            print(f"  - out of scope on {res.branch}: {path}", file=sys.stderr)
        if res.dirty_worktree_files and not res.allow_dirty:
            for path in res.dirty_worktree_files:
                print(
                    f"  - uncommitted/untracked in .worktrees/{res.task_id}: {path}",
                    file=sys.stderr,
                )
            print(
                "  Hint: commit changes in the worktree (or pass --allow-dirty for a mid-flight ownership check).",
                file=sys.stderr,
            )
        for path in res.main_dirty_owned:
            print(
                f"  - owned file modified in main checkout (should be in .worktrees/{res.task_id}): {path}",
                file=sys.stderr,
            )
        return 1

    dirty_note = (
        f" [WARNING: {len(res.dirty_worktree_files)} uncommitted file(s) allowed via --allow-dirty]"
        if res.dirty_worktree_files and res.allow_dirty
        else ""
    )
    print(
        f"CHECK OK for '{res.task_id}' ({len(res.touched_files)} file(s) touched on {res.branch}, "
        f"clean and within declared ownership).{dirty_note}"
    )
    return 0


def _cmd_claim(args: argparse.Namespace) -> int:
    repo = discover_repo()
    res = claim_task(
        repo,
        args.task_id,
        agent=args.agent,
        model=args.model,
        resume=args.resume,
        base_ref=args.base,
    )
    action = "Resumed" if res.resumed else "Claimed"
    print(f"{action} task '{res.task_id}'")
    print(f"  Branch:   {res.branch} (base: {res.base_ref} @ {res.base_commit[:10]})")
    print(f"  Worktree: {res.worktree}")
    print(f"  Owned:    {', '.join(res.owned_files)}")
    print(f"  Git cmd:  git -C {res.worktree} status")
    return 0


def _cmd_pass(args: argparse.Namespace) -> int:
    repo = discover_repo()
    sha, report_path = pass_task(
        repo,
        args.task_id,
        note=args.note,
        commit_wip_changes=args.commit_wip,
        allow_dirty=args.allow_dirty,
        base_ref=args.base,
    )
    rep = read_report(repo, args.task_id)
    dur_suffix = f", duration: {rep.meta['duration']}" if rep and rep.meta.get("duration") else ""
    print(f"Passed task '{args.task_id}' (status: passed @ {sha[:10]}{dur_suffix})")
    print(f"  Report: {report_path}")
    print(f"  Resume: baton claim {args.task_id} --resume --agent <agent> --model <model>")
    return 0


def _cmd_release(args: argparse.Namespace) -> int:
    repo = discover_repo()
    sha, report_path = release_task(
        repo,
        args.task_id,
        note=args.note,
        base_ref=args.base,
    )
    rep = read_report(repo, args.task_id)
    dur_suffix = f", duration: {rep.meta['duration']}" if rep and rep.meta.get("duration") else ""
    print(f"Released task '{args.task_id}' (status: done @ {sha[:10]}{dur_suffix})")
    print(f"  Report: {report_path}")
    print(
        "  Next:   ready for coordinator review & merge "
        "(run 'baton status --coordinator' for merge commands)."
    )
    return 0


def _cmd_recover(args: argparse.Namespace) -> int:
    repo = discover_repo()
    msg = recover_task(
        repo,
        args.task_id,
        reason=args.reason,
        abandon=args.abandon,
        force=args.force,
        reset=args.reset,
        discard_wip=args.discard_wip,
        base_ref=args.base,
    )
    print(msg)
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    repo = discover_repo()
    cleaned = cleanup_tasks(
        repo,
        task_id=args.task_id,
        base_ref=args.base,
        force=args.force,
    )
    if not cleaned:
        print("Nothing to clean up (no merged, unlocked task worktrees/branches).")
        return 0
    for line in cleaned:
        print(f"  {line}")
    return 0


def _cmd_roster(args: argparse.Namespace) -> int:
    if args.roster and (args.init or args.check):
        raise BatonError("--roster is for listing profiles. Run --init or --check with the operator roster.")
    repo_root = None
    if args.init or args.check:
        try:
            repo_root = discover_repo().main_root
        except GitError:
            pass  # Roster management also works outside a target repository.
    roster_path = Path(args.roster).expanduser() if args.roster else operator_roster_path(repo_root)
    if args.init:
        target, created = init_roster(roster_path, force=args.force)
        if args.json:
            print(json.dumps({"path": str(target), "created": created}, indent=2))
            return 0
        if created:
            print(f"Created starter roster at {target}")
            print("Edit profile paths/models for your machine, then run: baton roster --check")
        else:
            print(f"Roster already exists at {target} (pass --force to overwrite).")
        return 0

    roster = load_roster(roster_path)
    if args.check:
        checks = check_roster(roster)
        all_ok = all(c.ok for c in checks)
        if args.json:
            print(
                json.dumps(
                    {
                        "path": str(roster.path),
                        "ok": all_ok,
                        "profiles": [c.to_dict() for c in checks],
                    },
                    indent=2,
                )
            )
            return 0 if all_ok else 1
        print(f"Roster check ({roster.path}):")
        for c in checks:
            if not c.enabled:
                print(f"  {c.name:<20} OFF  (disabled in roster.json)")
                continue
            status_word = "OK" if c.ok else "FAIL"
            ver = f" [{c.version_output}]" if c.version_output else ""
            age = f" verified={c.age_days}d ago" if c.age_days is not None else ""
            print(f"  {c.name:<20} {status_word:<4} {c.resolved_binary or '(missing)'}{ver}{age}")
            for err in c.errors:
                print(f"    ERROR:   {err}", file=sys.stderr)
            for warn in c.warnings:
                print(f"    WARNING: {warn}", file=sys.stderr)
        return 0 if all_ok else 1

    if args.json:
        print(
            json.dumps(
                {
                    "path": str(roster.path),
                    "version": roster.version,
                    "profiles": [p.to_dict() for p in roster.profiles],
                },
                indent=2,
            )
        )
        return 0

    print(f"Roster ({roster.path}):")
    for p in roster.profiles:
        effort = f" ({p.effort})" if p.effort else ""
        verified = p.verified_utc or "unverified"
        disabled_tag = " [DISABLED]" if not p.enabled else ""
        strengths_tag = f" strengths=[{', '.join(p.strengths)}]" if p.strengths else ""
        print(
            f"  {p.name:<20} {p.lab:<12} {p.model}{effort:<10} {p.binary}"
            f"  [verified: {verified}]{disabled_tag}{strengths_tag}"
        )
    return 0


def _cmd_spawn(args: argparse.Namespace) -> int:
    repo = discover_repo()
    roster_path = operator_roster_path(repo.main_root)
    roster = load_roster(roster_path)
    if args.profile not in roster.profiles_by_name:
        known = ", ".join(sorted(roster.profiles_by_name))
        raise BatonError(
            f"Unknown profile '{args.profile}' in {roster.path} (available: {known})."
        )
    profile = roster.profiles_by_name[args.profile]

    extra_prompt = args.prompt
    if args.prompt_file:
        pf = Path(args.prompt_file).expanduser()
        if not pf.is_file():
            raise BatonError(f"Prompt file not found: {pf}")
        extra_prompt = pf.read_text(encoding="utf-8")

    plan = build_spawn_plan(
        repo,
        args.task_id,
        profile,
        resume=args.resume,
        base_ref=args.base,
        extra_prompt=extra_prompt,
    )

    if args.dry_run:
        if args.json:
            print(json.dumps(plan.to_dict(), indent=2))
        else:
            print(f"DRY RUN spawn '{plan.task_id}' with profile '{plan.profile.name}':")
            print(f"  CWD:  {plan.cwd}")
            print(f"  Log:  {plan.log_path}")
            print(f"  Argv: {json.dumps(list(plan.argv))}")
        return 0

    pid, rc = execute_spawn(plan, background=args.background)
    if args.background:
        print(
            f"Spawned '{plan.task_id}' in background (profile={plan.profile.name}, pid={pid})"
        )
        print(f"  Log: {plan.log_path}")
        return 0

    print(
        f"Spawned '{plan.task_id}' finished (profile={plan.profile.name}, exit={rc})"
    )
    print(f"  Log: {plan.log_path}")
    return rc if rc is not None else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if "BATON_WORKER" in os.environ and (
            args.command in ("spawn", "recover", "cleanup")
            or (args.command == "roster" and (args.init or args.check))
        ):
            raise BatonError(f"'{args.command}' is a coordinator-only operation for spawned workers.")
        if getattr(args, "task_id", None) is not None:
            validate_task_id(args.task_id)
        if args.command == "init":
            return _cmd_init()
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "check":
            return _cmd_check(args)
        if args.command == "claim":
            return _cmd_claim(args)
        if args.command == "pass":
            return _cmd_pass(args)
        if args.command == "release":
            return _cmd_release(args)
        if args.command == "recover":
            return _cmd_recover(args)
        if args.command == "cleanup":
            return _cmd_cleanup(args)
        if args.command == "roster":
            return _cmd_roster(args)
        if args.command == "spawn":
            return _cmd_spawn(args)
        raise BatonError(f"Unknown command: {args.command}")
    except (BatonError, OSError) as exc:
        print(f"baton: error: {exc}", file=sys.stderr)
        return 1
