"""Git primitives for agent-baton (always anchored via --git-common-dir)."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from . import BatonError, GitError
from .board import TASK_ID_RE

GIT_SAFETY_ARGS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


def validate_task_id(task_id: str) -> None:
    if not TASK_ID_RE.fullmatch(task_id):
        raise BatonError(f"Invalid task ID {task_id!r}.")


@dataclass(frozen=True)
class RepoPaths:
    main_root: Path
    common_dir: Path
    handoff_dir: Path
    locks_dir: Path
    reports_dir: Path
    worktrees_dir: Path
    board_path: Path

    def task_path(self, directory: Path, task_id: str, suffix: str = "", prefix: str = "") -> Path:
        validate_task_id(task_id)
        path = directory / f"{prefix}{task_id}{suffix}"
        try:
            safe = directory.resolve() == directory and not path.is_symlink() and path.resolve().parent == directory
        except RuntimeError:
            safe = False
        if not safe:
            raise BatonError(f"Unsafe baton path for task '{task_id}': {path}.")
        return path

    def worktree_for(self, task_id: str) -> Path:
        return self.task_path(self.worktrees_dir, task_id)

    def lock_for(self, task_id: str) -> Path:
        return self.task_path(self.locks_dir, task_id, ".lock")

    def report_for(self, task_id: str) -> Path:
        return self.task_path(self.reports_dir, task_id, ".md")

    def log_for(self, task_id: str) -> Path:
        return self.task_path(self.handoff_dir / "logs", task_id, ".log")


def branch_for(task_id: str) -> str:
    validate_task_id(task_id)
    return f"agent/{task_id}"


def run_git(
    args: Sequence[str],
    cwd: Path,
    check: bool = True,
    pass_fds: Tuple[int, ...] = (),
) -> subprocess.CompletedProcess:
    cmd = ["git", "--no-pager", *GIT_SAFETY_ARGS, *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            pass_fds=pass_fds,
        )
    except FileNotFoundError as exc:
        raise GitError("git executable not found on PATH.") from exc

    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise GitError(f"git {' '.join(args)} failed (exit {proc.returncode}): {detail}")
    return proc


def discover_repo(cwd: Optional[Path] = None) -> RepoPaths:
    """Resolve main repo root and shared .handoff/.worktrees via --git-common-dir."""
    start = (cwd or Path.cwd()).resolve()

    inside = run_git(["rev-parse", "--is-inside-work-tree"], cwd=start, check=False)
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        bare = run_git(["rev-parse", "--is-bare-repository"], cwd=start, check=False)
        if bare.returncode == 0 and bare.stdout.strip() == "true":
            raise GitError("Bare git repositories are not supported by agent-baton.")
        raise GitError(f"Not inside a git working tree: {start}")

    common_proc = run_git(["rev-parse", "--git-common-dir"], cwd=start)
    raw_common = common_proc.stdout.strip()
    if os.path.isabs(raw_common):
        common_dir = Path(raw_common).resolve()
    else:
        common_dir = Path(os.path.normpath(os.path.join(str(start), raw_common))).resolve()

    if common_dir.name != ".git":
        raise GitError(
            f"Unexpected git common directory '{common_dir}' (expected a '.git' directory)."
        )

    main_root = common_dir.parent.resolve()
    handoff_dir = main_root / ".handoff"
    return RepoPaths(
        main_root=main_root,
        common_dir=common_dir,
        handoff_dir=handoff_dir,
        locks_dir=handoff_dir / "locks",
        reports_dir=handoff_dir / "reports",
        worktrees_dir=main_root / ".worktrees",
        board_path=handoff_dir / "BOARD.md",
    )


def ensure_has_commits(repo: RepoPaths) -> str:
    """Verify the repository has at least one commit and return HEAD SHA."""
    proc = run_git(["rev-parse", "--verify", "HEAD"], cwd=repo.main_root, check=False)
    if proc.returncode != 0:
        raise GitError(
            f"Repository at {repo.main_root} has no commits yet. "
            "Create an initial commit before using baton."
        )
    return proc.stdout.strip()


def resolve_ref(repo: RepoPaths, ref: str) -> str:
    """Resolve a git ref to its full 40-char commit SHA."""
    if not ref or ref.startswith("-"):
        raise GitError(f"Invalid git reference {ref!r}.")
    proc = run_git(
        ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        cwd=repo.main_root,
        check=False,
    )
    if proc.returncode != 0:
        raise GitError(
            f"Git reference '{ref}' does not exist in {repo.main_root}."
        )
    return proc.stdout.strip()


def branch_exists(repo: RepoPaths, branch: str) -> bool:
    proc = run_git(
        ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo.main_root,
        check=False,
    )
    return proc.returncode == 0


def is_ancestor(repo: RepoPaths, ancestor_commit: str, descendant_ref: str) -> bool:
    if ancestor_commit.startswith("-") or descendant_ref.startswith("-"):
        raise GitError("Ancestry checks require git references without leading '-'.")
    proc = run_git(
        ["merge-base", "--is-ancestor", ancestor_commit, descendant_ref],
        cwd=repo.main_root,
        check=False,
    )
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    detail = (proc.stderr or proc.stdout or "").strip()
    raise GitError(
        f"Could not verify ancestry ({ancestor_commit} <= {descendant_ref}): {detail}"
    )


def list_registered_worktrees(repo: RepoPaths) -> List[Path]:
    proc = run_git(["worktree", "list", "--porcelain", "-z"], cwd=repo.main_root)
    paths: List[Path] = []
    for line in proc.stdout.split("\0"):
        if line.startswith("worktree "):
            raw = line[len("worktree ") :]
            paths.append(Path(raw).resolve())
    return paths


def worktree_is_registered(repo: RepoPaths, worktree_path: Path) -> bool:
    target = worktree_path.resolve()
    return target in list_registered_worktrees(repo)


def add_worktree_new_branch(
    repo: RepoPaths,
    worktree_path: Path,
    branch: str,
    base_ref: str,
    pass_fds: Tuple[int, ...] = (),
) -> None:
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    run_git(
        ["worktree", "add", "-b", branch, str(worktree_path), base_ref],
        cwd=repo.main_root,
        pass_fds=pass_fds,
    )


def add_worktree_existing_branch(
    repo: RepoPaths,
    worktree_path: Path,
    branch: str,
    pass_fds: Tuple[int, ...] = (),
) -> None:
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    run_git(
        ["worktree", "add", str(worktree_path), branch],
        cwd=repo.main_root,
        pass_fds=pass_fds,
    )


def remove_worktree(repo: RepoPaths, worktree_path: Path, force: bool = False) -> None:
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(worktree_path))
    run_git(args, cwd=repo.main_root)


def delete_branch(repo: RepoPaths, branch: str, force: bool = False) -> None:
    flag = "-D" if force else "-d"
    run_git(["branch", flag, branch], cwd=repo.main_root)


def head_sha(target_dir: Path) -> str:
    return run_git(["rev-parse", "HEAD"], cwd=target_dir).stdout.strip()


def head_branch(target_dir: Path) -> str:
    return run_git(["branch", "--show-current"], cwd=target_dir).stdout.strip()


def default_base_ref(repo: RepoPaths) -> str:
    return head_branch(repo.main_root) or "main"


def commits_ahead(repo: RepoPaths, base_ref: str, branch: str) -> int:
    out = run_git(
        ["rev-list", "--count", f"{base_ref}..{branch}"],
        cwd=repo.main_root,
    ).stdout.strip()
    return int(out)


def dirty_files(target_dir: Path, include_ignored: bool = False) -> List[str]:
    """Return modified, staged, and untracked paths, optionally including ignored files."""
    args = ["status", "--porcelain=v1", "-z", "-uall"]
    if include_ignored:
        args.append("--ignored=matching")
    proc = run_git(args, cwd=target_dir)
    if not proc.stdout:
        return []
    entries = proc.stdout.split("\0")
    files: List[str] = []
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        idx += 1
        if not entry:
            continue
        status_xy = entry[:2]
        path = entry[3:]
        if path:
            files.append(path)
        # Renames/copies emit an extra NUL-separated source path right after destination.
        if status_xy[0] in ("R", "C") or status_xy[1] in ("R", "C"):
            if idx < len(entries):
                old_path = entries[idx]
                idx += 1
                if old_path:
                    files.append(old_path)
    return sorted(set(files))


def branch_committed_files(repo: RepoPaths, base_ref: str, branch: str) -> List[str]:
    """Return sorted files touched on branch since its merge-base with base_ref."""
    proc = run_git(
        ["diff", "--no-renames", "--name-only", "-z", f"{base_ref}...refs/heads/{branch}", "--"],
        cwd=repo.main_root,
    )
    if not proc.stdout:
        return []
    return sorted({p for p in proc.stdout.split("\0") if p})


def tracked_files_under(repo: RepoPaths, rel_paths: Sequence[str]) -> List[str]:
    proc = run_git(["ls-files", "-z", "--", *rel_paths], cwd=repo.main_root)
    if not proc.stdout:
        return []
    return sorted({p for p in proc.stdout.split("\0") if p})


_IGNORED_ASSET_NOISE = {
    ".handoff/",
    ".worktrees/",
    "__pycache__/",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".DS_Store",
}


def list_ignored_local_assets(repo: RepoPaths) -> List[str]:
    """Return notable gitignored files/dirs present in main_root (absent in linked worktrees)."""
    proc = run_git(
        ["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
        cwd=repo.main_root,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    assets: List[str] = []
    for entry in proc.stdout.split("\0"):
        if not entry:
            continue
        if entry in _IGNORED_ASSET_NOISE or entry.endswith(".pyc") or entry.endswith("/.DS_Store"):
            continue
        top = entry.split("/", 1)[0]
        if top in (".handoff", ".worktrees", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"):
            continue
        assets.append(entry)
    return sorted(set(assets))


def commit_wip(worktree_path: Path, message: str) -> str:
    run_git(["add", "-A"], cwd=worktree_path)
    run_git(["commit", "-m", message], cwd=worktree_path)
    return head_sha(worktree_path)
