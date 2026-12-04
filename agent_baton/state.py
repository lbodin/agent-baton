"""Locking, report frontmatter, task state derivation, and core baton operations."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import shutil
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from . import (
    BatonError,
    BoardError,
    GitError,
    LockExistsError,
    OwnershipError,
    StateError,
)
from .board import (
    Board,
    TASK_ID_RE,
    TaskSpec,
    find_dependency_errors,
    find_ownership_overlaps,
    load_board,
    path_within_owned,
    paths_overlap,
    transitive_dependencies,
)
from .git_ops import (
    RepoPaths,
    add_worktree_existing_branch,
    add_worktree_new_branch,
    branch_committed_files,
    branch_exists,
    branch_for,
    commit_wip,
    commits_ahead,
    default_base_ref,
    delete_branch,
    dirty_files,
    ensure_has_commits,
    head_branch,
    head_sha,
    is_ancestor,
    remove_worktree,
    resolve_ref,
    run_git,
    validate_task_id,
    worktree_is_registered,
)

LOCK_PHASE_CLAIMING = "claiming"
LOCK_PHASE_ACTIVE = "active"
PARTIAL_GUARD_SECONDS = 30.0

FRONTMATTER_ORDER = (
    "task",
    "status",
    "branch",
    "commit",
    "base_ref",
    "claimed_utc",
    "updated_utc",
    "duration_seconds",
    "duration",
    "agent",
    "model",
    "dirty",
    "recovered_from",
    "recovery_reason",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(value: str) -> Optional[datetime]:
    if not value:
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def format_duration(seconds: int) -> str:
    secs = max(0, int(seconds))
    hours, rem = divmod(secs, 3600)
    minutes, sec = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h{minutes:02d}m{sec:02d}s"
    if minutes > 0:
        return f"{minutes}m{sec:02d}s"
    return f"{sec}s"


def _timing_meta(claimed_utc: str, updated_utc: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    if claimed_utc:
        result["claimed_utc"] = claimed_utc
    start = parse_utc_iso(claimed_utc)
    end = parse_utc_iso(updated_utc)
    if start is not None and end is not None:
        elapsed = max(0, int(round((end - start).total_seconds())))
        result["duration_seconds"] = str(elapsed)
        result["duration"] = format_duration(elapsed)
    return result


@dataclass
class LockInfo:
    task: str
    agent: str
    model: str
    branch: str
    worktree: str
    base_ref: str
    base_commit: str
    claimed_utc: str
    phase: str
    activated_utc: Optional[str] = None
    claim_id: Optional[str] = None

    def to_dict(self) -> Dict[str, object]:
        data: Dict[str, object] = {
            "task": self.task,
            "agent": self.agent,
            "model": self.model,
            "branch": self.branch,
            "worktree": self.worktree,
            "base_ref": self.base_ref,
            "base_commit": self.base_commit,
            "claimed_utc": self.claimed_utc,
            "phase": self.phase,
        }
        if self.activated_utc is not None:
            data["activated_utc"] = self.activated_utc
        if self.claim_id is not None:
            data["claim_id"] = self.claim_id
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, object]) -> "LockInfo":
        return cls(
            task=str(data.get("task", "")),
            agent=str(data.get("agent", "unknown")),
            model=str(data.get("model", "unknown")),
            branch=str(data.get("branch", "")),
            worktree=str(data.get("worktree", "")),
            base_ref=str(data.get("base_ref") or ""),
            base_commit=str(data.get("base_commit", "")),
            claimed_utc=str(data.get("claimed_utc", "")),
            phase=str(data.get("phase", LOCK_PHASE_CLAIMING)),
            activated_utc=(
                str(data["activated_utc"])
                if data.get("activated_utc") is not None
                else None
            ),
            claim_id=str(data["claim_id"]) if data.get("claim_id") else None,
        )


@dataclass
class ReportData:
    meta: Dict[str, str]
    body: str
    path: Path

    @property
    def status(self) -> str:
        return self.meta.get("status", "").strip().lower()

    @property
    def commit(self) -> str:
        return self.meta.get("commit", "").strip()


@dataclass
class TaskRuntimeState:
    task_id: str
    state: str  # UNCLAIMED, BLOCKED, ACTIVE, PARTIAL, PASSED, DONE_UNMERGED, DONE_MERGED
    lock: Optional[LockInfo]
    report: Optional[ReportData]
    worktree_exists: bool
    worktree_registered: bool
    branch_exists: bool
    dirty_worktree_files: Tuple[str, ...]
    partial_reason: Optional[str]
    lock_age_seconds: Optional[float]
    blocked_reasons: Tuple[str, ...]
    on_board: bool = True
    worktree_status_error: Optional[str] = None
    warnings: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, object]:
        return {
            "task_id": self.task_id,
            "state": self.state,
            "on_board": self.on_board,
            "lock": self.lock.to_dict() if self.lock else None,
            "report": dict(self.report.meta) if self.report else None,
            "worktree_exists": self.worktree_exists,
            "worktree_registered": self.worktree_registered,
            "branch_exists": self.branch_exists,
            "dirty_worktree_files": list(self.dirty_worktree_files),
            "worktree_status_error": self.worktree_status_error,
            "warnings": list(self.warnings),
            "partial_reason": self.partial_reason,
            "lock_age_seconds": (
                round(self.lock_age_seconds, 1)
                if self.lock_age_seconds is not None
                else None
            ),
            "blocked_reasons": list(self.blocked_reasons),
        }


@dataclass
class CheckResult:
    task_id: str
    base_ref: str
    branch: str
    owned_files: Tuple[str, ...]
    touched_files: Tuple[str, ...]
    out_of_scope_files: Tuple[str, ...]
    main_dirty_owned: Tuple[str, ...]
    main_dirty_other: Tuple[str, ...]
    dirty_worktree_files: Tuple[str, ...] = ()
    allow_dirty: bool = False

    @property
    def ok(self) -> bool:
        dirty_fail = bool(self.dirty_worktree_files) and not self.allow_dirty
        return not self.out_of_scope_files and not self.main_dirty_owned and not dirty_fail

    def to_dict(self) -> Dict[str, object]:
        return {
            "task_id": self.task_id,
            "ok": self.ok,
            "base_ref": self.base_ref,
            "branch": self.branch,
            "owned_files": list(self.owned_files),
            "touched_files": list(self.touched_files),
            "out_of_scope_files": list(self.out_of_scope_files),
            "dirty_worktree_files": list(self.dirty_worktree_files),
            "allow_dirty": self.allow_dirty,
            "main_dirty_owned": list(self.main_dirty_owned),
            "main_dirty_other": list(self.main_dirty_other),
        }


@dataclass
class ClaimResult:
    task_id: str
    branch: str
    worktree: Path
    base_ref: str
    base_commit: str
    owned_files: Tuple[str, ...]
    resumed: bool
    claim_id: str
    worktree_created: bool


@contextmanager
def _task_guard(repo: RepoPaths, task_id: str, blocking: bool = True) -> Iterator[int]:
    """Serialize mutations for one task across processes, including lock replacement."""
    guard_path = repo.task_path(repo.locks_dir, task_id, prefix=".guard.")
    guard_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(guard_path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StateError(f"A Baton operation is still running for '{task_id}'. Retry after it exits.") from exc
        yield fd
    finally:
        os.close(fd)


def _write_temp_and_fsync(directory: Path, prefix: str, content: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    tmp_path = directory / f".tmp.{prefix}.{uuid.uuid4().hex}"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return tmp_path


def acquire_lock_atomic(repo: RepoPaths, lock_info: LockInfo) -> Path:
    """Atomically publish a lock file using link(2) (zero ownerless-lock window)."""
    lock_path = repo.lock_for(lock_info.task)
    payload = json.dumps(lock_info.to_dict(), indent=2, sort_keys=True) + "\n"
    tmp_path = _write_temp_and_fsync(repo.locks_dir, lock_info.task, payload)
    try:
        os.link(str(tmp_path), str(lock_path))
    except FileExistsError as exc:
        existing = read_lock(repo, lock_info.task)
        if existing is not None:
            raise LockExistsError(
                f"Task '{lock_info.task}' is already locked "
                f"(phase={existing.phase}, agent={existing.agent}, model={existing.model}, "
                f"claimed={existing.claimed_utc}). Pick another task or ask the coordinator."
            ) from exc
        raise LockExistsError(
            f"Task '{lock_info.task}' is already locked at {lock_path}."
        ) from exc
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            raise LockExistsError(
                f"Task '{lock_info.task}' is already locked at {lock_path}."
            ) from exc
        raise
    finally:
        try:
            os.unlink(str(tmp_path))
        except OSError:
            pass
    return lock_path


def _require_claim_owner(repo: RepoPaths, lock_info: LockInfo) -> None:
    current = read_lock(repo, lock_info.task)
    if not current or not lock_info.claim_id or current.claim_id != lock_info.claim_id:
        raise StateError(f"Claim for '{lock_info.task}' was superseded during setup.")


def _upgrade_lock_active(repo: RepoPaths, lock_info: LockInfo) -> Path:
    """Replace this claim's lock while its task guard is held."""
    _require_claim_owner(repo, lock_info)
    lock_path = repo.lock_for(lock_info.task)
    active = replace(lock_info, phase=LOCK_PHASE_ACTIVE, activated_utc=utc_now_iso())
    payload = json.dumps(active.to_dict(), indent=2, sort_keys=True) + "\n"
    tmp_path = _write_temp_and_fsync(repo.locks_dir, f"{lock_info.task}.active", payload)
    try:
        os.replace(str(tmp_path), str(lock_path))
    except Exception:
        try:
            os.unlink(str(tmp_path))
        except OSError:
            pass
        raise
    return lock_path


def read_lock(repo: RepoPaths, task_id: str) -> Optional[LockInfo]:
    lock_path = repo.lock_for(task_id)
    if not lock_path.exists():
        return None
    try:
        if not lock_path.is_file():
            raise ValueError("Lock path is not a regular file.")
        raw = json.loads(lock_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Lock payload is not a JSON object.")
        info = LockInfo.from_dict(raw)
        if not info.task:
            info.task = task_id
        return info
    except (OSError, ValueError) as exc:
        return LockInfo(
            task=task_id,
            agent="corrupt",
            model="corrupt",
            branch=branch_for(task_id),
            worktree=str(repo.worktree_for(task_id)),
            base_ref="",
            base_commit="",
            claimed_utc="",
            phase=f"corrupt ({exc})",
        )


def remove_lock(repo: RepoPaths, task_id: str) -> bool:
    lock_path = repo.lock_for(task_id)
    try:
        os.unlink(str(lock_path))
        return True
    except FileNotFoundError:
        return False
    except (IsADirectoryError, PermissionError):
        if not lock_path.is_dir():
            raise
        shutil.rmtree(lock_path)
        return True


def _format_yaml_scalar(value: str) -> str:
    if value == "" or any(ch in value for ch in (":", "#", "\n", "\r", '"')) or value != value.strip():
        return json.dumps(value)
    return value


def _parse_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    return s


def read_report(repo: RepoPaths, task_id: str) -> Optional[ReportData]:
    path = repo.report_for(task_id)
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    meta: Dict[str, str] = {}
    body = text
    if lines and lines[0].strip() == "---":
        end_idx: Optional[int] = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            for line in lines[1:end_idx]:
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or ":" not in stripped:
                    continue
                key, val = stripped.split(":", 1)
                meta[key.strip()] = _parse_yaml_scalar(val)
            body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return ReportData(meta=meta, body=body, path=path)


def write_report_atomic(
    repo: RepoPaths,
    task_id: str,
    meta: Dict[str, str],
    note: Optional[str] = None,
    preserve_body: bool = True,
) -> Path:
    """Atomically write/update .handoff/reports/<task-id>.md with YAML frontmatter."""
    existing = read_report(repo, task_id) if preserve_body else None
    body = existing.body.rstrip() if existing and existing.body.strip() else ""

    if not body:
        body = f"# Task Report: {task_id}"
    stamp = meta.get("updated_utc") or utc_now_iso()
    status = meta.get("status", "update")
    header_meta_bits: List[str] = []
    if meta.get("agent") or meta.get("model"):
        header_meta_bits.append(f"{meta.get('agent', 'unknown')}/{meta.get('model', 'unknown')}")
    if meta.get("duration"):
        header_meta_bits.append(f"duration: {meta['duration']}")
    meta_suffix = f" — {', '.join(header_meta_bits)}" if header_meta_bits else ""
    if note:
        addition = f"\n\n## {status.upper()} ({stamp}{meta_suffix})\n\n{note.strip()}"
        body = body + addition
    elif meta.get("claimed_utc") or meta.get("duration"):
        timing_line = (
            f"Claimed `{meta.get('claimed_utc', 'unknown')}` -> "
            f"`{stamp}` ({meta.get('duration', 'n/a')}), commit `{meta.get('commit', '')[:10]}`."
        )
        addition = f"\n\n## {status.upper()} ({stamp}{meta_suffix})\n\n{timing_line}"
        body = body + addition

    ordered_keys = [k for k in FRONTMATTER_ORDER if k in meta and meta[k] != ""]
    extra_keys = sorted(k for k in meta if k not in FRONTMATTER_ORDER and meta[k] != "")

    header_lines = ["---"]
    for key in ordered_keys + extra_keys:
        header_lines.append(f"{key}: {_format_yaml_scalar(str(meta[key]))}")
    header_lines.append("---")

    full_text = "\n".join(header_lines) + "\n\n" + body.strip() + "\n"
    report_path = repo.report_for(task_id)
    tmp_path = _write_temp_and_fsync(repo.reports_dir, f"report.{task_id}", full_text)
    try:
        os.replace(str(tmp_path), str(report_path))
    except Exception:
        try:
            os.unlink(str(tmp_path))
        except OSError:
            pass
        raise
    return report_path


def _lock_age_seconds(lock: LockInfo) -> Optional[float]:
    dt = parse_utc_iso(lock.claimed_utc)
    if dt is None:
        return None
    return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())


def check_dependencies_satisfied(
    repo: RepoPaths,
    task: TaskSpec,
    base_ref: str,
) -> List[str]:
    """Return human-readable reasons why task's Depends On are not yet satisfied."""
    reasons: List[str] = []
    for pred_id in task.depends_on:
        pred_lock = read_lock(repo, pred_id)
        if pred_lock is not None:
            reasons.append(
                f"predecessor '{pred_id}' is still locked (phase={pred_lock.phase})"
            )
            continue
        pred_report = read_report(repo, pred_id)
        if pred_report is None or pred_report.status != "done":
            actual = pred_report.status if pred_report and pred_report.status else "not done"
            reasons.append(f"predecessor '{pred_id}' report status is '{actual}' (need 'done')")
            continue
        if not pred_report.commit:
            reasons.append(f"predecessor '{pred_id}' report is missing 'commit' SHA")
            continue
        try:
            merged = is_ancestor(repo, pred_report.commit, base_ref)
        except GitError as exc:
            reasons.append(f"predecessor '{pred_id}' commit check failed: {exc}")
            continue
        if not merged:
            reasons.append(
                f"predecessor '{pred_id}' commit {pred_report.commit[:10]} is not merged into '{base_ref}'"
            )
    return reasons


def _verify_worktree(repo: RepoPaths, worktree: Path, branch: str) -> None:
    root = run_git(["rev-parse", "--show-toplevel"], cwd=worktree).stdout.strip()
    common = run_git(["rev-parse", "--git-common-dir"], cwd=worktree).stdout.strip()
    if Path(root).resolve() != worktree or (worktree / common).resolve() != repo.common_dir:
        raise GitError(f"{worktree} does not open as a worktree of {repo.main_root}.")
    current = head_branch(worktree)
    if current != branch:
        raise GitError(f"Worktree {worktree} is on '{current or 'detached HEAD'}', expected '{branch}'.")


def inspect_task_state(
    repo: RepoPaths,
    task_id: str,
    base_ref: str,
    task_spec: Optional[TaskSpec] = None,
) -> TaskRuntimeState:
    lock = read_lock(repo, task_id)
    report = read_report(repo, task_id)
    wt_path = repo.worktree_for(task_id)
    wt_exists = wt_path.exists()
    wt_registered = worktree_is_registered(repo, wt_path)
    br_name = branch_for(task_id)
    br_exists = branch_exists(repo, br_name)

    wt_dirty: Tuple[str, ...] = ()
    wt_status_error: Optional[str] = None
    if wt_exists:
        try:
            if not wt_registered or not wt_path.is_dir():
                raise GitError(f"{wt_path} is not an available registered worktree.")
            _verify_worktree(repo, wt_path, br_name)
            wt_dirty = tuple(dirty_files(wt_path))
        except GitError as exc:
            wt_status_error = str(exc)

    lock_age = _lock_age_seconds(lock) if lock is not None else None
    partial_reason: Optional[str] = None
    blocked_reasons: List[str] = []
    warnings: List[str] = []
    if wt_status_error:
        warnings.append(wt_status_error)
    if report and report.status == "done" and report.commit and br_exists:
        if resolve_ref(repo, f"refs/heads/{br_name}") != report.commit:
            warnings.append(f"Branch '{br_name}' has moved since release of {report.commit[:10]}.")

    if lock is not None:
        if lock.phase != LOCK_PHASE_ACTIVE:
            state = "PARTIAL"
            partial_reason = f"lock stuck in phase '{lock.phase}'"
        elif not wt_exists or wt_status_error:
            state = "PARTIAL"
            partial_reason = f"lock is active but worktree {wt_path} is missing or unavailable"
        else:
            state = "ACTIVE"
    elif report is not None and report.status == "done":
        merged = False
        if report.commit:
            try:
                merged = is_ancestor(repo, report.commit, base_ref)
            except GitError:
                merged = False
        state = "DONE_MERGED" if merged else "DONE_UNMERGED"
    elif report is not None and report.status == "passed":
        state = "PASSED"
    else:
        if task_spec is not None and task_spec.depends_on:
            blocked_reasons = check_dependencies_satisfied(repo, task_spec, base_ref)
        state = "BLOCKED" if blocked_reasons else "UNCLAIMED"

    return TaskRuntimeState(
        task_id=task_id,
        state=state,
        lock=lock,
        report=report,
        worktree_exists=wt_exists,
        worktree_registered=wt_registered,
        branch_exists=br_exists,
        dirty_worktree_files=wt_dirty,
        partial_reason=partial_reason,
        lock_age_seconds=lock_age,
        blocked_reasons=tuple(blocked_reasons),
        on_board=task_spec is not None,
        worktree_status_error=wt_status_error,
        warnings=tuple(warnings),
    )


def discover_all_task_ids(repo: RepoPaths, board: Optional[Board]) -> List[str]:
    ordered: List[str] = []
    seen = set()
    if board is not None:
        for task in board.tasks:
            ordered.append(task.task_id)
            seen.add(task.task_id)
    if repo.locks_dir.is_dir():
        for p in sorted(repo.locks_dir.glob("*.lock")):
            tid = p.stem
            if TASK_ID_RE.fullmatch(tid) and tid not in seen:
                ordered.append(tid)
                seen.add(tid)
    if repo.reports_dir.is_dir():
        for p in sorted(repo.reports_dir.glob("*.md")):
            tid = p.stem
            if TASK_ID_RE.fullmatch(tid) and tid not in seen:
                ordered.append(tid)
                seen.add(tid)
    if repo.worktrees_dir.is_dir():
        for p in sorted(repo.worktrees_dir.iterdir()):
            if p.is_dir() and TASK_ID_RE.fullmatch(p.name) and p.name not in seen:
                ordered.append(p.name)
                seen.add(p.name)
    return ordered


def _require_task(board: Board, task_id: str) -> TaskSpec:
    validate_task_id(task_id)
    if task_id not in board.tasks_by_id:
        raise BoardError(f"Task '{task_id}' is not defined in .handoff/BOARD.md.")
    return board.tasks_by_id[task_id]


def _recorded_base(
    lock: Optional[LockInfo], report: Optional[ReportData], fallback: str
) -> str:
    if lock and lock.base_ref:
        return lock.base_ref
    return (report.meta.get("base_ref") if report else None) or fallback


def _check_claim_ownership(
    repo: RepoPaths,
    board: Board,
    task: TaskSpec,
    base_ref: str,
) -> None:
    dep_errors = find_dependency_errors(board)
    if dep_errors:
        raise BoardError("Invalid BOARD.md dependencies:\n- " + "\n- ".join(dep_errors))

    ancestors = transitive_dependencies(board)
    overlaps: List[str] = []

    for other in board.tasks:
        if other.task_id == task.task_id:
            continue
        other_state = inspect_task_state(repo, other.task_id, base_ref, other)
        # Always block overlap with any currently active/partial/passed task.
        is_in_flight = other_state.state in ("ACTIVE", "PARTIAL", "PASSED")
        # Also block overlap with any concurrently eligible task (not ordered by Depends On).
        is_ordered = (
            other.task_id in ancestors.get(task.task_id, set())
            or task.task_id in ancestors.get(other.task_id, set())
        )
        if not is_in_flight and (is_ordered or other_state.state == "DONE_MERGED"):
            continue
        for pa in task.owned_files:
            for pb in other.owned_files:
                if paths_overlap(pa, pb):
                    overlaps.append(
                        f"'{task.task_id}' ('{pa}') overlaps with '{other.task_id}' "
                        f"('{pb}', state={other_state.state})"
                    )

    if overlaps:
        raise OwnershipError(
            "Ownership conflict prevents claiming:\n- " + "\n- ".join(overlaps)
        )


def claim_task(
    repo: RepoPaths,
    task_id: str,
    agent: str = "unknown",
    model: str = "unknown",
    resume: bool = False,
    base_ref: Optional[str] = None,
    _after_lock_hook: Optional[Callable[[Path], None]] = None,
) -> ClaimResult:
    """Atomically claim a task into a dedicated linked git worktree."""
    with _task_guard(repo, task_id):
        ensure_has_commits(repo)
        board = load_board(repo.board_path)
        task = _require_task(board, task_id)
        report = read_report(repo, task_id)
        effective_base = base_ref or _recorded_base(None, report, board.base_branch)
        base_commit = resolve_ref(repo, effective_base)

        # Validate ownership & board integrity before acquiring lock.
        _check_claim_ownership(repo, board, task, effective_base)

        # Check report status transitions.
        if report is not None and report.status == "done":
            raise StateError(
                f"Task '{task_id}' is already marked 'status: done' (commit {report.commit[:10]})."
            )
        if report is not None and report.status == "passed":
            if not resume:
                raise StateError(
                    f"Task '{task_id}' is in 'status: passed'. "
                    f"Run 'baton claim {task_id} --resume' to continue it."
                )
        elif resume:
            raise StateError(
                f"Cannot --resume task '{task_id}': report is not in 'status: passed'."
            )

        # Enforce Depends On (durable done report + git merge-base ancestry on live base).
        blocked = check_dependencies_satisfied(repo, task, effective_base)
        if blocked:
            raise StateError(
                f"Cannot claim '{task_id}' due to unmet Depends On:\n- " + "\n- ".join(blocked)
            )

        existing = read_lock(repo, task_id)
        if existing is not None:
            raise LockExistsError(
                f"Task '{task_id}' is already locked (phase={existing.phase}, agent={existing.agent})."
            )
        wt_path = repo.worktree_for(task_id)
        br_name = branch_for(task_id)
        wt_exists = wt_path.exists()
        wt_registered = worktree_is_registered(repo, wt_path)
        br_exists = branch_exists(repo, br_name)

        if not resume:
            if wt_exists or wt_registered or br_exists:
                raise StateError(
                    f"Cannot fresh-claim '{task_id}': stale worktree ({wt_exists}) or "
                    f"branch '{br_name}' ({br_exists}) already exists. "
                    "Inspect with 'baton status' or clean up before claiming."
                )
        else:
            if not br_exists:
                raise StateError(
                    f"Cannot --resume '{task_id}': expected branch '{br_name}' does not exist."
                )
            if wt_exists and not wt_registered:
                raise StateError(
                    f"Cannot --resume '{task_id}': directory {wt_path} exists but is not a registered git worktree."
                )

        claim_id = uuid.uuid4().hex
        lock_info = LockInfo(
            task=task_id,
            agent=agent,
            model=model,
            branch=br_name,
            worktree=str(wt_path),
            base_ref=effective_base,
            base_commit=base_commit,
            claimed_utc=utc_now_iso(),
            phase=LOCK_PHASE_CLAIMING,
            claim_id=claim_id,
        )

        # Step 1: Atomic link(2) publish in 'claiming' phase.
        lock_path = acquire_lock_atomic(repo, lock_info)

    # Optional test hook to simulate a crash right between lock publish and worktree setup.
    if _after_lock_hook is not None:
        _after_lock_hook(lock_path)

    with _task_guard(repo, task_id) as guard_fd:
        _require_claim_owner(repo, lock_info)
        # Git keeps the guard if the claiming process is interrupted during setup.
        try:
            if not resume:
                add_worktree_new_branch(repo, wt_path, br_name, base_commit, pass_fds=(guard_fd,))
            elif wt_exists and wt_registered:
                _verify_worktree(repo, wt_path, br_name)
            else:
                add_worktree_existing_branch(repo, wt_path, br_name, pass_fds=(guard_fd,))
        except (GitError, OSError):
            # Keep PARTIAL when Git left anything behind for the coordinator to inspect.
            if (
                not wt_path.exists()
                and not worktree_is_registered(repo, wt_path)
                and (resume or not branch_exists(repo, br_name))
            ):
                remove_lock(repo, task_id)
            raise
        _upgrade_lock_active(repo, lock_info)

    return ClaimResult(
        task_id=task_id,
        branch=br_name,
        worktree=wt_path,
        base_ref=effective_base,
        base_commit=base_commit,
        owned_files=task.owned_files,
        resumed=resume,
        claim_id=claim_id,
        worktree_created=not wt_exists,
    )


def rollback_spawn_claim(repo: RepoPaths, claim: ClaimResult) -> None:
    """Undo setup for a worker that could not start, if the claim still belongs to it."""
    with _task_guard(repo, claim.task_id):
        lock = read_lock(repo, claim.task_id)
        if not lock or lock.claim_id != claim.claim_id:
            return
        if claim.worktree_created:
            _verify_worktree(repo, claim.worktree, claim.branch)
            if dirty_files(claim.worktree, include_ignored=True):
                raise StateError(f"Launch failed and {claim.worktree} now contains work. Claim preserved.")
            if not claim.resumed and resolve_ref(repo, f"refs/heads/{claim.branch}") != claim.base_commit:
                raise StateError(f"Launch failed and '{claim.branch}' has moved. Claim preserved.")
            remove_worktree(repo, claim.worktree)
        if not claim.resumed:
            delete_branch(repo, claim.branch, force=True)
        remove_lock(repo, claim.task_id)


def check_task(
    repo: RepoPaths,
    task_id: str,
    base_ref: Optional[str] = None,
    allow_dirty: bool = False,
) -> CheckResult:
    """Verify a task's branch & worktree stay clean and strictly within BOARD.md owned paths."""
    ensure_has_commits(repo)
    board = load_board(repo.board_path)
    task = _require_task(board, task_id)
    report = read_report(repo, task_id)
    effective_base = base_ref or _recorded_base(read_lock(repo, task_id), report, board.base_branch)
    resolve_ref(repo, effective_base)

    br_name = branch_for(task_id)
    wt_path = repo.worktree_for(task_id)
    if not branch_exists(repo, br_name):
        raise StateError(f"Branch '{br_name}' does not exist for task '{task_id}'.")
    if report and report.status == "done" and resolve_ref(repo, f"refs/heads/{br_name}") != report.commit:
        raise StateError(f"Branch '{br_name}' has moved since release of {report.commit[:10]}.")

    touched = set(branch_committed_files(repo, effective_base, br_name))
    wt_dirty: Tuple[str, ...] = ()
    if wt_path.exists():
        if not wt_path.is_dir() or not worktree_is_registered(repo, wt_path):
            raise StateError(f"Cannot check '{task_id}': worktree {wt_path} is unavailable.")
        _verify_worktree(repo, wt_path, br_name)
        wt_dirty = tuple(dirty_files(wt_path))
        touched.update(wt_dirty)

    sorted_touched = tuple(sorted(touched))
    out_of_scope = tuple(
        f for f in sorted_touched if not path_within_owned(f, task.owned_files)
    )

    # Mode A hygiene: detect accidental edits made on <main-root> instead of .worktrees/<id>.
    main_dirty = dirty_files(repo.main_root)
    main_dirty_owned = tuple(
        f for f in main_dirty if path_within_owned(f, task.owned_files)
    )
    main_dirty_other = tuple(
        f for f in main_dirty if f not in set(main_dirty_owned)
    )

    return CheckResult(
        task_id=task_id,
        base_ref=effective_base,
        branch=br_name,
        owned_files=task.owned_files,
        touched_files=sorted_touched,
        out_of_scope_files=out_of_scope,
        main_dirty_owned=main_dirty_owned,
        main_dirty_other=main_dirty_other,
        dirty_worktree_files=wt_dirty,
        allow_dirty=allow_dirty,
    )


def pass_task(
    repo: RepoPaths,
    task_id: str,
    note: Optional[str] = None,
    commit_wip_changes: bool = False,
    allow_dirty: bool = False,
    base_ref: Optional[str] = None,
) -> Tuple[str, Path]:
    """Hand off a task mid-flight: write status=passed report, release lock, keep branch/worktree."""
    with _task_guard(repo, task_id):
        ensure_has_commits(repo)
        board = load_board(repo.board_path)
        _require_task(board, task_id)
        lock = read_lock(repo, task_id)
        if lock is None:
            raise StateError(f"Task '{task_id}' is not currently locked.")
        if lock.phase != LOCK_PHASE_ACTIVE:
            raise StateError(
                f"Task '{task_id}' is in PARTIAL state (phase={lock.phase}); "
                "coordinator should use 'baton recover'."
            )
        effective_base = base_ref or lock.base_ref or board.base_branch
        resolve_ref(repo, effective_base)

        wt_path = repo.worktree_for(task_id)
        if not wt_path.is_dir() or not worktree_is_registered(repo, wt_path):
            raise StateError(
                f"Worktree {wt_path} is missing/unregistered; coordinator should use 'baton recover'."
            )

        _verify_worktree(repo, wt_path, branch_for(task_id))
        wt_dirty = dirty_files(wt_path)
        if wt_dirty:
            if commit_wip_changes:
                check_res = check_task(repo, task_id, effective_base, allow_dirty=True)
                if check_res.out_of_scope_files:
                    raise OwnershipError(
                        f"Cannot commit WIP for '{task_id}': out-of-scope files in worktree:\n- "
                        + "\n- ".join(check_res.out_of_scope_files)
                    )
                msg = f"WIP ({task_id}): {note}" if note else f"WIP ({task_id}): handoff checkpoint"
                commit_wip(wt_path, msg)
                wt_dirty = []
            elif not allow_dirty:
                raise StateError(
                    f"Worktree {wt_path} has uncommitted changes ({len(wt_dirty)} file(s)). "
                    "Commit your WIP first, or pass --commit-wip or --allow-dirty."
                )

        check_res = check_task(repo, task_id, effective_base, allow_dirty=allow_dirty)
        if check_res.main_dirty_owned:
            raise OwnershipError(
                f"Main checkout at {repo.main_root} has uncommitted edits to '{task_id}' owned files:\n- "
                + "\n- ".join(check_res.main_dirty_owned)
                + "\nMove those edits into the worktree before passing."
            )
        if check_res.out_of_scope_files:
            raise OwnershipError(
                f"Task '{task_id}' touched out-of-scope files:\n- "
                + "\n- ".join(check_res.out_of_scope_files)
            )

        sha = head_sha(wt_path)
        now_utc = utc_now_iso()
        meta: Dict[str, str] = {
            "task": task_id,
            "status": "passed",
            "branch": branch_for(task_id),
            "commit": sha,
            "base_ref": effective_base,
            "updated_utc": now_utc,
            "agent": lock.agent,
            "model": lock.model,
        }
        meta.update(_timing_meta(lock.claimed_utc, now_utc))
        if wt_dirty:
            meta["dirty"] = "true"

        report_path = write_report_atomic(repo, task_id, meta, note=note, preserve_body=True)
        remove_lock(repo, task_id)
        return sha, report_path


def release_task(
    repo: RepoPaths,
    task_id: str,
    note: Optional[str] = None,
    base_ref: Optional[str] = None,
) -> Tuple[str, Path]:
    """Mark a task complete: verify clean worktree + ownership, write status=done, release lock."""
    with _task_guard(repo, task_id):
        ensure_has_commits(repo)
        board = load_board(repo.board_path)
        _require_task(board, task_id)
        lock = read_lock(repo, task_id)
        if lock is None:
            raise StateError(f"Task '{task_id}' is not currently locked.")
        if lock.phase != LOCK_PHASE_ACTIVE:
            raise StateError(
                f"Task '{task_id}' is in PARTIAL state (phase={lock.phase}); "
                "coordinator should use 'baton recover'."
            )
        effective_base = base_ref or lock.base_ref or board.base_branch
        resolve_ref(repo, effective_base)

        wt_path = repo.worktree_for(task_id)
        if not wt_path.is_dir() or not worktree_is_registered(repo, wt_path):
            raise StateError(
                f"Worktree {wt_path} is missing/unregistered; coordinator should use 'baton recover'."
            )

        _verify_worktree(repo, wt_path, branch_for(task_id))
        wt_dirty = dirty_files(wt_path)
        if wt_dirty:
            raise StateError(
                f"Cannot release '{task_id}': worktree {wt_path} has uncommitted changes:\n- "
                + "\n- ".join(wt_dirty)
                + "\nCommit or discard them before running 'baton release'."
            )

        check_res = check_task(repo, task_id, effective_base)
        if check_res.main_dirty_owned:
            raise OwnershipError(
                f"Cannot release '{task_id}': main checkout at {repo.main_root} has uncommitted edits "
                "to owned files:\n- " + "\n- ".join(check_res.main_dirty_owned)
            )
        if check_res.out_of_scope_files:
            raise OwnershipError(
                f"Cannot release '{task_id}': branch touched files outside BOARD.md ownership:\n- "
                + "\n- ".join(check_res.out_of_scope_files)
            )

        sha = head_sha(wt_path)
        if sha == lock.base_commit or not commits_ahead(repo, effective_base, sha):
            raise StateError(
                f"Cannot release '{task_id}': no task commits ahead of '{effective_base}'. "
                "Commit the task work before releasing, or use 'baton pass' to hand off."
            )
        now_utc = utc_now_iso()
        meta: Dict[str, str] = {
            "task": task_id,
            "status": "done",
            "branch": branch_for(task_id),
            "commit": sha,
            "base_ref": effective_base,
            "updated_utc": now_utc,
            "agent": lock.agent,
            "model": lock.model,
        }
        meta.update(_timing_meta(lock.claimed_utc, now_utc))
        report_path = write_report_atomic(repo, task_id, meta, note=note, preserve_body=True)
        remove_lock(repo, task_id)
        return sha, report_path


def recover_task(
    repo: RepoPaths,
    task_id: str,
    reason: str,
    abandon: bool = False,
    force: bool = False,
    reset: bool = False,
    discard_wip: bool = False,
    base_ref: Optional[str] = None,
) -> str:
    """Coordinator-only recovery for PARTIAL or abandoned ACTIVE locks."""
    with _task_guard(repo, task_id, blocking=False):
        if not reason or not reason.strip():
            raise StateError("Recovery requires a non-empty --reason.")

        ensure_has_commits(repo)
        board = load_board(repo.board_path) if repo.board_path.exists() else None
        lock = read_lock(repo, task_id)
        if lock is None:
            raise StateError(f"Task '{task_id}' has no lock to recover.")

        fallback = board.base_branch if board else default_base_ref(repo)
        effective_base = base_ref or _recorded_base(lock, read_report(repo, task_id), fallback)
        resolve_ref(repo, effective_base)
        task_spec = board.tasks_by_id.get(task_id) if board else None
        rt = inspect_task_state(repo, task_id, effective_base, task_spec)
        wt_path = repo.worktree_for(task_id)
        br_name = branch_for(task_id)

        if rt.state == "ACTIVE" and not abandon:
            raise StateError(
                f"Task '{task_id}' holds an ACTIVE lock (agent={lock.agent}, model={lock.model}, "
                f"claimed={lock.claimed_utc}) with an intact worktree. "
                "Verify the previous session is dead, then re-run with --abandon --reason \"...\"."
            )

        if (
            rt.state == "PARTIAL"
            and lock.phase == LOCK_PHASE_CLAIMING
            and rt.lock_age_seconds is not None
            and rt.lock_age_seconds < PARTIAL_GUARD_SECONDS
            and not force
        ):
            raise StateError(
                f"Task '{task_id}' entered 'claiming' only {rt.lock_age_seconds:.1f}s ago "
                f"(< {int(PARTIAL_GUARD_SECONDS)}s guard; another claim may still be running). "
                "Wait briefly or pass --force if you verified the process died."
            )

        branch_sha = resolve_ref(repo, f"refs/heads/{br_name}") if rt.branch_exists else None
        ahead = commits_ahead(repo, effective_base, branch_sha) if branch_sha else 0
        has_dirty = bool(rt.dirty_worktree_files)
        unknown = rt.worktree_status_error
        has_local_files = has_dirty
        if rt.worktree_exists and not unknown and not has_dirty and (reset or rt.state == "PARTIAL"):
            try:
                has_local_files = bool(dirty_files(wt_path, include_ignored=True))
            except GitError as exc:
                unknown = str(exc)
        has_wip = ahead > 0 or has_local_files or bool(unknown)

        if reset:
            if has_wip and not discard_wip:
                detail = unknown or f"{ahead} commit(s) ahead of '{effective_base}' or local worktree files"
                raise StateError(
                    f"Refusing --reset on '{task_id}': {detail}. "
                    "Pass --discard-wip after checking the worktree to authorize deletion."
                )
            if rt.worktree_registered:
                git_file = wt_path / ".git"
                if discard_wip and wt_path.is_dir() and not git_file.exists() and not git_file.is_symlink():
                    # Git can repair a missing gitfile while reporting its initial lookup error.
                    run_git(["worktree", "repair", str(wt_path)], cwd=repo.main_root, check=False)
                remove_worktree(repo, wt_path, force=True)
            elif wt_path.exists():
                if wt_path.is_dir():
                    shutil.rmtree(wt_path)
                else:
                    wt_path.unlink()
            if branch_exists(repo, br_name):
                delete_branch(repo, br_name, force=True)
            repo.report_for(task_id).unlink(missing_ok=True)
            remove_lock(repo, task_id)
            return f"Recovered '{task_id}' via --reset: task is now UNCLAIMED."

        if unknown or (not rt.branch_exists and (has_wip or rt.report)):
            detail = unknown or f"missing branch '{br_name}'"
            raise StateError(
                f"Cannot safely recover '{task_id}': {detail}. Worktree and lock preserved. "
                "Repair the checkout or use --reset --discard-wip after saving any work."
            )

        # An interrupted resume can have no commits and still have a durable handoff.
        if rt.report and rt.report.status == "done":
            remove_lock(repo, task_id)
            return f"Recovered '{task_id}': existing completion report preserved."
        if rt.state == "PARTIAL" and not has_wip and rt.report is None:
            if rt.worktree_registered:
                remove_worktree(repo, wt_path)
            if branch_exists(repo, br_name):
                delete_branch(repo, br_name, force=True)
            remove_lock(repo, task_id)
            return (
                f"Recovered PARTIAL claim '{task_id}' (no WIP found; reason: {reason.strip()}): "
                "removed stale lock/worktree. Task is now UNCLAIMED."
            )

        # Non-destructive default: preserve branch/worktree and mark status=passed for --resume.
        now_utc = utc_now_iso()
        meta: Dict[str, str] = {
            "task": task_id,
            "status": "passed",
            "branch": br_name,
            "commit": branch_sha or "",
            "base_ref": effective_base,
            "updated_utc": now_utc,
            "recovered_from": f"{lock.agent}/{lock.model}",
            "recovery_reason": reason.strip(),
        }
        meta.update(_timing_meta(lock.claimed_utc, now_utc))
        if has_dirty:
            meta["dirty"] = "true"

        note_lines = [
            f"Recovered by coordinator from `{lock.agent}` (`{lock.model}`, phase=`{lock.phase}`).",
            f"Reason: {reason.strip()}",
        ]
        if has_dirty:
            note_lines.append(
                f"WARNING: Worktree retains {len(rt.dirty_worktree_files)} uncommitted file(s): "
                + ", ".join(rt.dirty_worktree_files)
            )
        write_report_atomic(
            repo,
            task_id,
            meta,
            note="\n".join(note_lines),
            preserve_body=True,
        )
        remove_lock(repo, task_id)
        return (
            f"Recovered '{task_id}' non-destructively (WIP preserved, status=passed). "
            f"Resume with 'baton claim {task_id} --resume'."
        )


def cleanup_tasks(
    repo: RepoPaths,
    task_id: Optional[str] = None,
    base_ref: Optional[str] = None,
    force: bool = False,
) -> List[str]:
    """Prune merged, unlocked worktrees and branches (single task or all eligible)."""
    ensure_has_commits(repo)
    board = load_board(repo.board_path) if repo.board_path.exists() else None
    effective_base = base_ref or (board.base_branch if board else default_base_ref(repo))
    resolve_ref(repo, effective_base)

    targets = [task_id] if task_id is not None else discover_all_task_ids(repo, board)
    cleaned: List[str] = []

    for tid in targets:
        with _task_guard(repo, tid):
            lock = read_lock(repo, tid)
            wt_path = repo.worktree_for(tid)
            br_name = branch_for(tid)
            wt_exists = wt_path.exists()
            wt_registered = worktree_is_registered(repo, wt_path)
            br_exists = branch_exists(repo, br_name)

            if not wt_exists and not wt_registered and not br_exists:
                if task_id is not None:
                    cleaned.append(f"{tid}: already clean (no worktree or branch)")
                continue

            report = read_report(repo, tid)
            if not force and (
                (report and report.status == "passed") or (wt_exists and not wt_registered)
            ):
                if task_id is not None:
                    raise StateError(f"Cannot cleanup '{tid}': a handoff or unregistered files remain.")
                continue

            if lock is not None:
                if task_id is not None:
                    raise StateError(
                        f"Cannot cleanup '{tid}': task is currently locked (phase={lock.phase})."
                    )
                continue

            merged = False
            if br_exists:
                br_sha = resolve_ref(repo, f"refs/heads/{br_name}")
                merged = is_ancestor(repo, br_sha, effective_base)

            if not merged and not force:
                if task_id is not None:
                    raise StateError(
                        f"Cannot cleanup '{tid}': branch '{br_name}' is not merged into '{effective_base}'. "
                        "Merge it first or pass --force."
                    )
                continue

            if wt_registered:
                remove_worktree(repo, wt_path, force=force)
            elif wt_exists:
                if wt_path.is_dir():
                    shutil.rmtree(wt_path)
                else:
                    wt_path.unlink()
            if branch_exists(repo, br_name):
                delete_branch(repo, br_name, force=force)
            if report and report.status == "passed":
                report.path.unlink()
            cleaned.append(f"{tid}: removed worktree and branch '{br_name}'")

    return cleaned
