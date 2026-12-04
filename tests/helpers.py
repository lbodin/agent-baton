"""Shared helpers for building real temporary git repositories in tests."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_BATON = REPO_ROOT / "bin" / "baton"


def run_git(args: Sequence[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Baton Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "baton@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Baton Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "baton@example.com")
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=check,
    )


def create_temp_git_repo(
    initial_files: Optional[Dict[str, str]] = None,
    with_initial_commit: bool = True,
) -> Tuple[tempfile.TemporaryDirectory, Path]:
    tmp = tempfile.TemporaryDirectory(prefix="baton-test-")
    root = Path(tmp.name).resolve()
    run_git(["init", "-b", "main"], cwd=root)
    run_git(["config", "user.name", "Baton Test"], cwd=root)
    run_git(["config", "user.email", "baton@example.com"], cwd=root)

    if initial_files is None:
        initial_files = {
            "README.md": "# Test Repo\n",
            "app/core.py": "def core():\n    return 1\n",
            "app/other.py": "def other():\n    return 2\n",
        }
    for rel, content in initial_files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    if with_initial_commit:
        run_git(["add", "."], cwd=root)
        run_git(["commit", "-m", "initial commit"], cwd=root)

    return tmp, root


def make_board_md(rows: Sequence[Tuple[str, str, str, str, str]], base_branch: str = "main") -> str:
    lines = [
        "# Active Handoff Board",
        "",
        "- **Milestone:** `test-milestone`",
        f"- **Base branch / commit:** `{base_branch}` @ `HEAD`",
        "",
        "## Tasks (Disjoint File Ownership)",
        "",
        "| ID | Summary | Exclusive Owned Files | Depends On | Acceptance Check |",
        "|---|---|---|---|---|",
    ]
    for tid, summary, owned, deps, check in rows:
        lines.append(f"| `{tid}` | {summary} | {owned} | {deps} | `{check}` |")
    lines.append("")
    return "\n".join(lines)
