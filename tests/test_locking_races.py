"""Tests for concurrent os.link claim races and interrupted partial-claim detection + recovery."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from agent_baton import GitError, LockExistsError, StateError
from agent_baton.git_ops import branch_exists, discover_repo
from agent_baton.init_cmd import init_repo
from agent_baton.state import (
    LOCK_PHASE_ACTIVE,
    LOCK_PHASE_CLAIMING,
    claim_task,
    inspect_task_state,
    pass_task,
    read_lock,
    read_report,
    recover_task,
)
from tests.helpers import BIN_BATON, create_temp_git_repo, make_board_md, run_git


class SimulatedCrash(RuntimeError):
    """Injected interruption between atomic os.link lock publish and git worktree add."""


class TestLockingRacesAndRecovery(unittest.TestCase):
    @staticmethod
    def _interrupt_claim(lock_path: Path) -> None:
        raise SimulatedCrash(f"Interrupted after publishing {lock_path.name}")

    def _setup_repo(self) -> Path:
        tmp, root = create_temp_git_repo()
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)
        init_repo(repo)
        repo.board_path.write_text(
            make_board_md(
                [
                    ("T1", "Core work", "`app/core.py`", "—", "python3 -m unittest"),
                    ("T2", "Other work", "`app/other.py`", "—", "python3 -m unittest"),
                ]
            ),
            encoding="utf-8",
        )
        run_git(["add", "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore"], cwd=root)
        run_git(["commit", "-m", "baton init"], cwd=root)
        return root

    def test_interrupted_zero_commit_resume_returns_to_passed(self) -> None:
        repo = discover_repo(self._setup_repo())
        claim_task(repo, "T1")
        sha, _ = pass_task(repo, "T1", note="Investigation notes")
        with self.assertRaises(SimulatedCrash):
            claim_task(repo, "T1", resume=True, _after_lock_hook=self._interrupt_claim)

        recover_task(repo, "T1", reason="interrupted resume", force=True)
        self.assertEqual(inspect_task_state(repo, "T1", "main").state, "PASSED")
        self.assertTrue(branch_exists(repo, "agent/T1"))
        report = read_report(repo, "T1")
        self.assertEqual(report.commit, sha)
        self.assertIn("Investigation notes", report.body)
        self.assertTrue(claim_task(repo, "T1", resume=True).resumed)

    def test_unknown_worktree_contents_require_explicit_discard(self) -> None:
        for registered in (False, True):
            with self.subTest(registered=registered):
                repo = discover_repo(self._setup_repo())
                wt = repo.worktree_for("T1")
                if registered:
                    claim_task(repo, "T1")
                    (wt / ".git").unlink()
                else:
                    with self.assertRaises(SimulatedCrash):
                        claim_task(repo, "T1", _after_lock_hook=self._interrupt_claim)
                    wt.mkdir()
                local_work = wt / "investigation.txt"
                local_work.write_text("Save these notes\n")

                for reset in (False, True):
                    with self.assertRaisesRegex(StateError, "discard-wip"):
                        recover_task(repo, "T1", reason="unavailable checkout", force=True, reset=reset)
                    self.assertEqual(local_work.read_text(), "Save these notes\n")
                    self.assertIsNotNone(read_lock(repo, "T1"))

                recover_task(
                    repo, "T1", reason="notes saved elsewhere", force=True, reset=True, discard_wip=True
                )
                self.assertFalse(wt.exists())
                self.assertIsNone(read_lock(repo, "T1"))

    def test_superseded_claim_cannot_overwrite_second_worker(self) -> None:
        repo = discover_repo(self._setup_repo())

        def replace_claim(lock_path: Path) -> None:
            first_id = json.loads(lock_path.read_text())["claim_id"]
            recover_task(repo, "T1", reason="first claim stopped after publication", force=True)
            winner = claim_task(repo, "T1", agent="second")
            self.assertNotEqual(winner.claim_id, first_id)

        with self.assertRaisesRegex(StateError, "superseded"):
            claim_task(repo, "T1", agent="first", _after_lock_hook=replace_claim)
        lock = read_lock(repo, "T1")
        self.assertEqual((lock.agent, lock.phase), ("second", LOCK_PHASE_ACTIVE))

    def test_synchronous_setup_error_without_git_artifacts_releases_lock(self) -> None:
        repo = discover_repo(self._setup_repo())
        with patch("agent_baton.state.add_worktree_new_branch", side_effect=GitError("checkout failed")):
            with self.assertRaisesRegex(GitError, "checkout failed"):
                claim_task(repo, "T1")
        self.assertIsNone(read_lock(repo, "T1"))
        self.assertTrue(claim_task(repo, "T1").worktree.is_dir())

    def test_recover_corrupt_directory_lock(self) -> None:
        repo = discover_repo(self._setup_repo())
        repo.lock_for("T1").mkdir()
        (repo.lock_for("T1") / "invalid").touch()
        self.assertIn("UNCLAIMED", recover_task(repo, "T1", reason="invalid lock"))
        self.assertFalse(repo.lock_for("T1").exists())

    def test_concurrent_subprocess_claim_race_has_single_winner(self) -> None:
        root = self._setup_repo()
        repo = discover_repo(root)

        def run_claim(idx: int) -> subprocess.CompletedProcess:
            return subprocess.run(
                [
                    sys.executable,
                    str(BIN_BATON),
                    "claim",
                    "T1",
                    "--agent",
                    f"agent-{idx}",
                    "--model",
                    f"model-{idx}",
                ],
                cwd=str(root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )

        workers = 8
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run_claim, range(workers)))

        winners = [r for r in results if r.returncode == 0]
        losers = [r for r in results if r.returncode != 0]
        self.assertEqual(len(winners), 1, f"Expected 1 winner, got {len(winners)}: {results}")
        self.assertEqual(len(losers), workers - 1)

        # Lock payload must be complete JSON, phase=active, and have NO pid field.
        lock_raw = json.loads(repo.lock_for("T1").read_text(encoding="utf-8"))
        self.assertEqual(lock_raw["task"], "T1")
        self.assertEqual(lock_raw["phase"], LOCK_PHASE_ACTIVE)
        self.assertNotIn("pid", lock_raw)
        # No stray temp files left behind.
        leftover_tmps = list(repo.locks_dir.glob(".tmp.*"))
        self.assertEqual(leftover_tmps, [])
        self.assertTrue(repo.worktree_for("T1").is_dir())

    def test_interrupted_partial_claim_detected_and_recovered(self) -> None:
        root = self._setup_repo()
        repo = discover_repo(root)

        def crash_after_link(lock_path: Path) -> None:
            self.assertTrue(lock_path.exists())
            raw = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertEqual(raw["phase"], LOCK_PHASE_CLAIMING)
            self.assertNotIn("pid", raw)
            raise SimulatedCrash("killed right after os.link")

        with self.assertRaises(SimulatedCrash):
            claim_task(
                repo,
                "T1",
                agent="claude",
                model="opus",
                _after_lock_hook=crash_after_link,
            )

        # No worktree created, lock stuck in claiming phase -> PARTIAL.
        self.assertFalse(repo.worktree_for("T1").exists())
        rt = inspect_task_state(repo, "T1", "main")
        self.assertEqual(rt.state, "PARTIAL")
        self.assertIn("claiming", rt.partial_reason or "")

        # A second worker trying to claim T1 is cleanly rejected.
        with self.assertRaises(LockExistsError):
            claim_task(repo, "T1", agent="codex", model="gpt")

        # Recovery within 30s live-claim guard refuses without --force.
        with self.assertRaises(StateError):
            recover_task(repo, "T1", reason="crash test", force=False)

        # Recovery with --force cleans up stale lock and restores UNCLAIMED.
        msg = recover_task(repo, "T1", reason="verified process died", force=True)
        self.assertIn("UNCLAIMED", msg)
        self.assertIsNone(read_lock(repo, "T1"))
        self.assertEqual(inspect_task_state(repo, "T1", "main").state, "UNCLAIMED")

        # Fresh claim now succeeds cleanly.
        claimed = claim_task(repo, "T1", agent="gemini", model="pro")
        self.assertEqual(claimed.task_id, "T1")
        self.assertEqual(inspect_task_state(repo, "T1", "main").state, "ACTIVE")

    def test_partial_claim_old_lock_recovers_without_force(self) -> None:
        root = self._setup_repo()
        repo = discover_repo(root)

        def crash_after_link(lock_path: Path) -> None:
            # Backdate claimed_utc by 2 minutes to simulate an aged partial claim.
            data = json.loads(lock_path.read_text(encoding="utf-8"))
            old_ts = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            data["claimed_utc"] = old_ts
            lock_path.write_text(json.dumps(data), encoding="utf-8")
            raise SimulatedCrash("aged crash")

        with self.assertRaises(SimulatedCrash):
            claim_task(repo, "T1", agent="claude", model="opus", _after_lock_hook=crash_after_link)

        msg = recover_task(repo, "T1", reason="aged partial claim", force=False)
        self.assertIn("UNCLAIMED", msg)
        self.assertIsNone(read_lock(repo, "T1"))

    def test_active_lock_recovery_is_non_destructive_and_requires_abandon(self) -> None:
        root = self._setup_repo()
        repo = discover_repo(root)

        claimed = claim_task(repo, "T1", agent="codex", model="gpt")
        # Create both a commit AND uncommitted WIP inside the worktree.
        core_file = claimed.worktree / "app" / "core.py"
        core_file.write_text("def core():\n    return 10\n", encoding="utf-8")
        run_git(["add", "app/core.py"], cwd=claimed.worktree)
        run_git(["commit", "-m", "partial progress"], cwd=claimed.worktree)
        core_file.write_text("def core():\n    return 20  # uncommitted wip\n", encoding="utf-8")

        # Refuses without --abandon.
        with self.assertRaises(StateError):
            recover_task(repo, "T1", reason="session timed out", abandon=False)

        # With --abandon, preserves dirty WIP untouched and marks status=passed.
        msg = recover_task(repo, "T1", reason="session timed out", abandon=True)
        self.assertIn("status=passed", msg)
        self.assertIsNone(read_lock(repo, "T1"))
        self.assertIn("return 20", core_file.read_text(encoding="utf-8"))

        report = read_report(repo, "T1")
        self.assertIsNotNone(report)
        assert report is not None
        self.assertEqual(report.status, "passed")
        self.assertEqual(report.meta.get("dirty"), "true")
        self.assertEqual(report.meta.get("recovered_from"), "codex/gpt")
        self.assertEqual(report.meta.get("recovery_reason"), "session timed out")

        # Next agent can cleanly --resume and inherit the preserved WIP.
        resumed = claim_task(repo, "T1", agent="claude", model="opus", resume=True)
        self.assertTrue(resumed.resumed)
        self.assertIn("return 20", (resumed.worktree / "app" / "core.py").read_text(encoding="utf-8"))

        # --reset without --discard-wip refuses to destroy WIP.
        with self.assertRaises(StateError):
            recover_task(repo, "T1", reason="wipe", abandon=True, reset=True, discard_wip=False)

        # --reset --discard-wip wipes worktree/branch/lock/report cleanly.
        wipe_msg = recover_task(
            repo, "T1", reason="wipe confirmed", abandon=True, reset=True, discard_wip=True
        )
        self.assertIn("UNCLAIMED", wipe_msg)
        self.assertFalse(repo.worktree_for("T1").exists())
        self.assertIsNone(read_lock(repo, "T1"))
        self.assertIsNone(read_report(repo, "T1"))

    def test_missing_worktree_partial_preserves_branch_commits_for_resume(self) -> None:
        root = self._setup_repo()
        repo = discover_repo(root)

        claimed = claim_task(repo, "T1", agent="claude", model="opus")
        (claimed.worktree / "app" / "core.py").write_text("def core():\n    return 55\n", encoding="utf-8")
        run_git(["add", "app/core.py"], cwd=claimed.worktree)
        run_git(["commit", "-m", "committed before wt loss"], cwd=claimed.worktree)

        # Simulate external deletion of the worktree directory while lock is active.
        run_git(["worktree", "remove", "--force", str(claimed.worktree)], cwd=root)
        rt = inspect_task_state(repo, "T1", "main")
        self.assertEqual(rt.state, "PARTIAL")
        self.assertIn("missing or unavailable", rt.partial_reason or "")

        # Recover preserves the branch commit as status=passed (does not delete the branch!).
        msg = recover_task(repo, "T1", reason="worktree deleted externally")
        self.assertIn("status=passed", msg)
        self.assertIsNone(read_lock(repo, "T1"))

        # Resuming recreates the worktree directly from agent/T1 with the preserved commit intact.
        resumed = claim_task(repo, "T1", agent="gemini", model="pro", resume=True)
        self.assertTrue(resumed.worktree.is_dir())
        self.assertIn("return 55", (resumed.worktree / "app" / "core.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
