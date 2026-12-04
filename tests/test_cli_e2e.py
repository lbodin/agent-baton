"""End-to-end CLI subprocess tests (including symlink install and worktree-cwd invocation)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Sequence

from tests.helpers import BIN_BATON, create_temp_git_repo, make_board_md, run_git


class TestCliEndToEnd(unittest.TestCase):
    def _run_baton(self, bin_path: Path, args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(bin_path), *args],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    def test_fresh_board_and_non_main_default(self) -> None:
        for branch in ("main", "master"):
            with self.subTest(branch=branch):
                tmp, root = create_temp_git_repo()
                self.addCleanup(tmp.cleanup)
                if branch != "main":
                    run_git(["branch", "-m", branch], cwd=root)

                for args in (["status", "--json"], ["init"], ["status", "--json"], ["check", "--board"]):
                    result = self._run_baton(BIN_BATON, args, cwd=root)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if args[0] == "status":
                        self.assertEqual(json.loads(result.stdout)["base_ref"], branch)
                    elif args[0] == "check":
                        self.assertIn(f"base branch: {branch}", result.stdout)

    def test_cli_task_paths_reject_traversal_and_symlinks(self) -> None:
        tmp, root = create_temp_git_repo()
        self.addCleanup(tmp.cleanup)
        self.assertEqual(self._run_baton(BIN_BATON, ["init"], cwd=root).returncode, 0)
        sentinel = root / "app" / "core.py"
        original = sentinel.read_text()
        for args in (
            ["cleanup", "../app", "--force"],
            ["recover", "../app", "--reason", "invalid task ID"],
            ["check", "app/core"],
        ):
            with self.subTest(args=args):
                result = self._run_baton(BIN_BATON, args, cwd=root)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Invalid task ID", result.stderr)
                self.assertEqual(sentinel.read_text(), original)

        (root / ".worktrees" / "T1").symlink_to(root / "app", target_is_directory=True)
        result = self._run_baton(BIN_BATON, ["cleanup", "T1", "--force"], cwd=root)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Unsafe baton path", result.stderr)
        self.assertEqual(sentinel.read_text(), original)

    def test_symlink_invocation_and_both_main_and_worktree_cwd(self) -> None:
        tmp_repo, root = create_temp_git_repo()
        tmp_bin = tempfile.TemporaryDirectory(prefix="baton-bin-")
        self.addCleanup(tmp_repo.cleanup)
        self.addCleanup(tmp_bin.cleanup)

        # Invoke bin/baton through a symlink (mirrors ~/.local/bin/baton install).
        symlink_baton = Path(tmp_bin.name) / "baton"
        os.symlink(str(BIN_BATON), str(symlink_baton))

        # 1. baton init via symlink
        r_init = self._run_baton(symlink_baton, ["init"], cwd=root)
        self.assertEqual(r_init.returncode, 0, r_init.stderr)
        self.assertTrue((root / "AGENTS.md").exists())
        self.assertTrue((root / ".handoff" / "BOARD.md").exists())

        (root / ".handoff" / "BOARD.md").write_text(
            make_board_md(
                [
                    ("T1", "Core", "`app/core.py`", "—", "python3 -m unittest"),
                    ("T2", "Other", "`app/other.py`", "—", "python3 -m unittest"),
                ]
            ),
            encoding="utf-8",
        )
        run_git(["add", "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore"], cwd=root)
        run_git(["commit", "-m", "baton init"], cwd=root)

        # 2. baton check --board --json
        r_board = self._run_baton(symlink_baton, ["check", "--board", "--json"], cwd=root)
        self.assertEqual(r_board.returncode, 0, r_board.stderr)
        board_json = json.loads(r_board.stdout)
        self.assertTrue(board_json["ok"])
        self.assertEqual(len(board_json["board"]["tasks"]), 2)

        # 3. baton claim T1 from <main-root> (Mode A)
        r_claim = self._run_baton(
            symlink_baton,
            ["claim", "T1", "--agent", "claude", "--model", "opus"],
            cwd=root,
        )
        self.assertEqual(r_claim.returncode, 0, r_claim.stderr)
        wt = root / ".worktrees" / "T1"
        self.assertTrue(wt.is_dir())

        # Edit owned file inside worktree and commit.
        (wt / "app" / "core.py").write_text("def core():\n    return 123\n", encoding="utf-8")
        run_git(["add", "app/core.py"], cwd=wt)
        run_git(["commit", "-m", "T1 impl"], cwd=wt)

        # 4. Run status, check, and release from INSIDE the linked worktree (Mode B / --git-common-dir).
        r_status = self._run_baton(symlink_baton, ["status", "--json"], cwd=wt)
        self.assertEqual(r_status.returncode, 0, r_status.stderr)
        status_json = json.loads(r_status.stdout)
        self.assertEqual(Path(status_json["main_root"]).resolve(), root.resolve())
        t1_status = next(t for t in status_json["tasks"] if t["task_id"] == "T1")
        self.assertEqual(t1_status["state"], "ACTIVE")

        r_check = self._run_baton(symlink_baton, ["check", "T1", "--json"], cwd=wt)
        self.assertEqual(r_check.returncode, 0, r_check.stderr)
        self.assertTrue(json.loads(r_check.stdout)["ok"])

        r_rel = self._run_baton(symlink_baton, ["release", "T1", "--note", "done from wt"], cwd=wt)
        self.assertEqual(r_rel.returncode, 0, r_rel.stderr)
        # Worker-facing release output must NOT print bare git merge commands.
        self.assertNotIn("merge --no-ff", r_rel.stdout)
        self.assertIn("baton status --coordinator", r_rel.stdout)

        # Default `baton status` omits merge/cleanup commands; `--coordinator` includes them labeled COORDINATOR ONLY.
        r_st_worker = self._run_baton(symlink_baton, ["status"], cwd=root)
        self.assertEqual(r_st_worker.returncode, 0, r_st_worker.stderr)
        self.assertNotIn("merge --no-ff", r_st_worker.stdout)
        self.assertIn("awaiting coordinator merge", r_st_worker.stdout)

        r_st_coord = self._run_baton(symlink_baton, ["status", "--coordinator"], cwd=root)
        self.assertEqual(r_st_coord.returncode, 0, r_st_coord.stderr)
        self.assertIn("COORDINATOR ONLY", r_st_coord.stdout)
        self.assertIn(
            "core.hooksPath=/dev/null -c core.fsmonitor=false merge --no-ff refs/heads/agent/T1",
            r_st_coord.stdout,
        )

        # 5. Merge on main and cleanup via CLI.
        run_git(["merge", "--no-ff", "agent/T1", "-m", "Merge T1"], cwd=root)
        r_clean = self._run_baton(symlink_baton, ["cleanup"], cwd=root)
        self.assertEqual(r_clean.returncode, 0, r_clean.stderr)
        self.assertFalse(wt.exists())

        # 6. Direct shebang execution + `git baton` subcommand via git-baton symlink.
        git_baton = Path(tmp_bin.name) / "git-baton"
        os.symlink(str(BIN_BATON), str(git_baton))
        env = os.environ.copy()
        env["PATH"] = f"{tmp_bin.name}{os.pathsep}{env.get('PATH', '')}"
        r_direct = subprocess.run(
            [str(symlink_baton), "--version"],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(r_direct.returncode, 0, r_direct.stderr)
        self.assertIn("agent-baton", r_direct.stdout)

        r_git_sub = subprocess.run(
            ["git", "baton", "check", "--board"],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(r_git_sub.returncode, 0, r_git_sub.stderr)
        self.assertIn("BOARD OK", r_git_sub.stdout)

    def test_base_sha_drift_and_read_write_warnings_in_cli(self) -> None:
        tmp_repo, root = create_temp_git_repo()
        self.addCleanup(tmp_repo.cleanup)

        r_init = self._run_baton(BIN_BATON, ["init"], cwd=root)
        self.assertEqual(r_init.returncode, 0, r_init.stderr)
        run_git(["add", "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore"], cwd=root)
        run_git(["commit", "-m", "baton init"], cwd=root)

        initial_sha = run_git(["rev-parse", "--short", "main"], cwd=root).stdout.strip()
        board_md = (
            "# Active Handoff Board\n\n"
            f"- **Base branch / commit:** `main` @ `{initial_sha}`\n\n"
            "## Tasks\n\n"
            "| ID | Summary | Exclusive Owned Files | Read-Only Inputs | Depends On |\n"
            "|---|---|---|---|---|\n"
            "| `T1` | Reader | `app/core.py` | `app/other.py` | — |\n"
            "| `T2` | Writer | `app/other.py` | — | — |\n"
        )
        (root / ".handoff" / "BOARD.md").write_text(board_md, encoding="utf-8")

        # Advance main by 1 commit so board hint is behind live main.
        (root / "README.md").write_text("# Updated\n", encoding="utf-8")
        run_git(["add", "README.md"], cwd=root)
        run_git(["commit", "-m", "advance main"], cwd=root)

        r_status = self._run_baton(BIN_BATON, ["status", "--json"], cwd=root)
        self.assertEqual(r_status.returncode, 0, r_status.stderr)
        st = json.loads(r_status.stdout)
        self.assertEqual(st["board_base_hint"], initial_sha)
        self.assertIn("+1 commit(s) ahead", st["base_drift_note"])
        self.assertIsNone(st["base_drift_warning"])

        r_chk = self._run_baton(BIN_BATON, ["check", "--board", "--json"], cwd=root)
        self.assertEqual(r_chk.returncode, 0, r_chk.stderr)
        chk = json.loads(r_chk.stdout)
        self.assertTrue(chk["ok"])
        self.assertIn("+1 commit(s) ahead", chk["base_drift_note"])
        self.assertEqual(len(chk["warnings"]), 1)
        self.assertIn("Read-write overlap", chk["warnings"][0])

        # Bogus/diverged SHA triggers an explicit warning without crashing.
        (root / ".handoff" / "BOARD.md").write_text(
            board_md.replace(initial_sha, "deadbeef"),
            encoding="utf-8",
        )
        r_bad = self._run_baton(BIN_BATON, ["status", "--json"], cwd=root)
        self.assertEqual(r_bad.returncode, 0, r_bad.stderr)
        self.assertIn("does not resolve", json.loads(r_bad.stdout)["base_drift_warning"])

    def test_check_cli_rejects_dirty_worktree_unless_allow_dirty(self) -> None:
        tmp_repo, root = create_temp_git_repo()
        self.addCleanup(tmp_repo.cleanup)

        self.assertEqual(self._run_baton(BIN_BATON, ["init"], cwd=root).returncode, 0)
        (root / ".handoff" / "BOARD.md").write_text(
            make_board_md([("T1", "Core", "`app/core.py`", "—", "pytest")]),
            encoding="utf-8",
        )
        run_git(["add", "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore"], cwd=root)
        run_git(["commit", "-m", "init"], cwd=root)

        self.assertEqual(self._run_baton(BIN_BATON, ["claim", "T1"], cwd=root).returncode, 0)
        wt = root / ".worktrees" / "T1"
        (wt / "app" / "core.py").write_text("def core():\n    return 999\n", encoding="utf-8")

        r_fail = self._run_baton(BIN_BATON, ["check", "T1"], cwd=root)
        self.assertEqual(r_fail.returncode, 1)
        self.assertIn("uncommitted/untracked", r_fail.stderr)
        self.assertIn("--allow-dirty", r_fail.stderr)

        r_mid = self._run_baton(BIN_BATON, ["check", "T1", "--allow-dirty"], cwd=root)
        self.assertEqual(r_mid.returncode, 0, r_mid.stderr)
        self.assertIn("--allow-dirty", r_mid.stdout)


if __name__ == "__main__":
    unittest.main()
