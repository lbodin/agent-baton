"""Tests for full workflow lifecycle, ownership checks, Depends On ancestry, and cleanup."""

from __future__ import annotations

import unittest
from pathlib import Path

from agent_baton import GitError, OwnershipError, StateError
from agent_baton.git_ops import discover_repo
from agent_baton.init_cmd import init_repo
from agent_baton.state import (
    check_task,
    claim_task,
    cleanup_tasks,
    inspect_task_state,
    pass_task,
    read_report,
    release_task,
)
from tests.helpers import create_temp_git_repo, make_board_md, run_git


class TestWorkflowInvariants(unittest.TestCase):
    def _setup_repo(self, rows) -> Path:
        tmp, root = create_temp_git_repo()
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)
        init_repo(repo)
        repo.board_path.write_text(make_board_md(rows), encoding="utf-8")
        run_git(["add", "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore"], cwd=root)
        run_git(["commit", "-m", "baton init"], cwd=root)
        return root

    def test_committed_rename_checks_both_paths(self) -> None:
        root = self._setup_repo([("T1", "New module", "`app/new.py`", "—", "pytest")])
        repo = discover_repo(root)
        run_git(["config", "diff.renames", "true"], cwd=root)
        claim = claim_task(repo, "T1")
        run_git(["mv", "app/other.py", "app/new.py"], cwd=claim.worktree)
        run_git(["commit", "-m", "Move module"], cwd=claim.worktree)

        check = check_task(repo, "T1")
        self.assertEqual(check.touched_files, ("app/new.py", "app/other.py"))
        self.assertEqual(check.out_of_scope_files, ("app/other.py",))
        with self.assertRaisesRegex(OwnershipError, r"app/other\.py"):
            release_task(repo, "T1")

    def test_zero_commit_release_keeps_dependencies_blocked(self) -> None:
        root = self._setup_repo([
            ("T1", "Core update", "`app/core.py`", "—", "pytest"),
            ("T2", "Other update", "`app/other.py`", "`T1`", "pytest"),
        ])
        repo = discover_repo(root)
        claim_task(repo, "T1")

        with self.assertRaisesRegex(StateError, "no task commits"):
            release_task(repo, "T1")
        self.assertIsNone(read_report(repo, "T1"))
        self.assertEqual(inspect_task_state(repo, "T1", "main").state, "ACTIVE")
        with self.assertRaisesRegex(StateError, "unmet Depends On"):
            claim_task(repo, "T2")

    def test_workflow_keeps_explicit_claim_base_across_handoff(self) -> None:
        root = self._setup_repo([("T1", "Core update", "`app/core.py`", "—", "pytest")])
        repo = discover_repo(root)
        run_git(["switch", "-c", "develop"], cwd=root)
        (root / "app" / "other.py").write_text("# Develop-only change\n")
        run_git(["commit", "-am", "Develop base"], cwd=root)
        run_git(["switch", "main"], cwd=root)

        claim = claim_task(repo, "T1", base_ref="develop")
        self.assertEqual(check_task(repo, "T1").base_ref, "develop")
        pass_task(repo, "T1")
        self.assertEqual(claim_task(repo, "T1", resume=True).base_ref, "develop")
        (claim.worktree / "app" / "core.py").write_text("# Task change\n")
        run_git(["commit", "-am", "Task work"], cwd=claim.worktree)
        release_task(repo, "T1")
        self.assertEqual(check_task(repo, "T1").touched_files, ("app/core.py",))

        run_git(["commit", "--allow-empty", "-m", "Commit after release"], cwd=claim.worktree)
        state = inspect_task_state(repo, "T1", "main")
        self.assertTrue(any("moved since release" in warning for warning in state.warnings))
        with self.assertRaisesRegex(StateError, "moved since release"):
            check_task(repo, "T1")

    def test_pass_resume_release_and_done_refusal(self) -> None:
        root = self._setup_repo(
            [
                ("T1", "Core update", "`app/core.py`", "—", "pytest"),
                ("T2", "Other update", "`app/other.py`", "—", "pytest"),
            ]
        )
        repo = discover_repo(root)

        claimed = claim_task(repo, "T1", agent="claude", model="opus")
        core = claimed.worktree / "app" / "core.py"
        core.write_text("def core():\n    return 42\n", encoding="utf-8")

        # Dirty pass refused without --commit-wip or --allow-dirty.
        with self.assertRaises(StateError):
            pass_task(repo, "T1", note="wip")

        # Pass with --commit-wip commits cleanly and transitions to status=passed.
        sha1, _ = pass_task(repo, "T1", note="core parser done", commit_wip_changes=True)
        self.assertEqual(len(sha1), 40)
        self.assertEqual(inspect_task_state(repo, "T1", "main").state, "PASSED")

        # Plain claim on passed task is refused; --resume is required.
        with self.assertRaises(StateError):
            claim_task(repo, "T1", agent="gemini", model="pro", resume=False)

        resumed = claim_task(repo, "T1", agent="gemini", model="pro", resume=True)
        self.assertTrue(resumed.resumed)
        self.assertEqual(resumed.worktree, claimed.worktree)

        # Make final commit and release.
        core.write_text("def core():\n    return 99\n", encoding="utf-8")
        run_git(["add", "app/core.py"], cwd=resumed.worktree)
        run_git(["commit", "-m", "finalize core"], cwd=resumed.worktree)
        sha2, _ = release_task(repo, "T1", note="all tests green")
        self.assertNotEqual(sha1, sha2)

        rep = read_report(repo, "T1")
        assert rep is not None
        self.assertEqual(rep.status, "done")
        self.assertEqual(rep.commit, sha2)
        self.assertIn("core parser done", rep.body)
        self.assertIn("all tests green", rep.body)
        self.assertEqual(inspect_task_state(repo, "T1", "main").state, "DONE_UNMERGED")

        # Claiming a done task (with or without --resume) is refused.
        with self.assertRaises(StateError):
            claim_task(repo, "T1", agent="codex", model="gpt")
        with self.assertRaises(StateError):
            claim_task(repo, "T1", agent="codex", model="gpt", resume=True)

    def test_out_of_scope_branch_diff_rejected_on_check_and_release(self) -> None:
        root = self._setup_repo(
            [
                ("T1", "Core only", "`app/core.py`", "—", "pytest"),
            ]
        )
        repo = discover_repo(root)
        claimed = claim_task(repo, "T1", agent="codex", model="gpt")

        # Touch an unowned file on agent/T1.
        (claimed.worktree / "app" / "other.py").write_text("def other():\n    return 999\n", encoding="utf-8")
        run_git(["add", "app/other.py"], cwd=claimed.worktree)
        run_git(["commit", "-m", "stray edit"], cwd=claimed.worktree)

        chk = check_task(repo, "T1")
        self.assertFalse(chk.ok)
        self.assertEqual(chk.out_of_scope_files, ("app/other.py",))

        with self.assertRaises(OwnershipError):
            release_task(repo, "T1")

    def test_mode_a_main_checkout_leak_detected(self) -> None:
        root = self._setup_repo(
            [
                ("T1", "Core only", "`app/core.py`", "—", "pytest"),
            ]
        )
        repo = discover_repo(root)
        claim_task(repo, "T1", agent="gemini", model="pro")

        # Simulate careless Mode A edit directly on <main-root>/app/core.py.
        (root / "app" / "core.py").write_text("def core():\n    return -1\n", encoding="utf-8")

        chk = check_task(repo, "T1")
        self.assertFalse(chk.ok)
        self.assertEqual(chk.main_dirty_owned, ("app/core.py",))
        with self.assertRaises(OwnershipError):
            release_task(repo, "T1")

    def test_unmerged_depends_on_rejected_until_actually_merged_into_base(self) -> None:
        root = self._setup_repo(
            [
                ("T1", "Base refactor", "`app/core.py`", "—", "pytest"),
                ("T2", "Dependent work", "`app/core.py`, `app/other.py`", "`T1`", "pytest"),
            ]
        )
        repo = discover_repo(root)

        # T2 blocked before T1 even starts.
        with self.assertRaises(StateError):
            claim_task(repo, "T2", agent="gemini", model="pro")

        # Complete and release T1, but do NOT merge agent/T1 into main yet.
        c1 = claim_task(repo, "T1", agent="claude", model="opus")
        (c1.worktree / "app" / "core.py").write_text("def core():\n    return 7\n", encoding="utf-8")
        run_git(["add", "app/core.py"], cwd=c1.worktree)
        run_git(["commit", "-m", "T1 complete"], cwd=c1.worktree)
        release_task(repo, "T1")

        # Still blocked because T1's commit is NOT an ancestor of live main!
        with self.assertRaises(StateError) as ctx:
            claim_task(repo, "T2", agent="gemini", model="pro")
        self.assertIn("not merged into 'main'", str(ctx.exception))

        # Now merge agent/T1 into main.
        run_git(["merge", "--no-ff", "agent/T1", "-m", "Merge T1"], cwd=root)
        self.assertEqual(inspect_task_state(repo, "T1", "main").state, "DONE_MERGED")

        # Now T2 can be claimed and inherits T1's committed changes from live main!
        c2 = claim_task(repo, "T2", agent="gemini", model="pro")
        self.assertIn("return 7", (c2.worktree / "app" / "core.py").read_text(encoding="utf-8"))

        # Cleanup prunes merged T1 but leaves active T2 alone.
        cleaned = cleanup_tasks(repo)
        self.assertEqual(len(cleaned), 1)
        self.assertIn("T1", cleaned[0])
        self.assertFalse(repo.worktree_for("T1").exists())
        self.assertTrue(repo.worktree_for("T2").exists())

    def test_overlapping_board_ownership_rejected_on_claim(self) -> None:
        root = self._setup_repo(
            [
                ("T1", "Whole app dir", "`app/`", "—", "pytest"),
                ("T2", "Single file inside app", "`app/core.py`", "—", "pytest"),
            ]
        )
        repo = discover_repo(root)
        with self.assertRaises(OwnershipError):
            claim_task(repo, "T1", agent="claude", model="opus")

    def test_cleanup_refuses_unmerged_or_locked_without_force(self) -> None:
        root = self._setup_repo(
            [
                ("T1", "Core", "`app/core.py`", "—", "pytest"),
            ]
        )
        repo = discover_repo(root)
        c1 = claim_task(repo, "T1", agent="claude", model="opus")
        (c1.worktree / "app" / "core.py").write_text("def core():\n    return 5\n", encoding="utf-8")
        run_git(["add", "app/core.py"], cwd=c1.worktree)
        run_git(["commit", "-m", "T1 work"], cwd=c1.worktree)

        # Refuses locked task.
        with self.assertRaises(StateError):
            cleanup_tasks(repo, task_id="T1")

        release_task(repo, "T1")
        # Refuses unmerged task without --force.
        with self.assertRaises(StateError):
            cleanup_tasks(repo, task_id="T1", force=False)

        # Succeeds after merge.
        run_git(["merge", "--no-ff", "agent/T1", "-m", "Merge T1"], cwd=root)
        cleaned = cleanup_tasks(repo, task_id="T1")
        self.assertEqual(len(cleaned), 1)
        self.assertFalse(repo.worktree_for("T1").exists())

    def test_untracked_file_in_new_nested_dir_checked_accurately(self) -> None:
        root = self._setup_repo(
            [
                ("T1", "Nested new test", "`tests/feature/test_new.py`", "—", "pytest"),
            ]
        )
        repo = discover_repo(root)
        claimed = claim_task(repo, "T1", agent="claude", model="opus")

        new_file = claimed.worktree / "tests" / "feature" / "test_new.py"
        new_file.parent.mkdir(parents=True, exist_ok=True)
        new_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")

        # Default check fails on uncommitted/untracked worktree files even if in scope!
        chk_strict = check_task(repo, "T1")
        self.assertFalse(chk_strict.ok)
        self.assertEqual(chk_strict.out_of_scope_files, ())
        self.assertEqual(chk_strict.dirty_worktree_files, ("tests/feature/test_new.py",))

        # Mid-flight ownership check with allow_dirty=True succeeds cleanly.
        chk_mid = check_task(repo, "T1", allow_dirty=True)
        self.assertTrue(chk_mid.ok, f"Expected nested untracked owned file to pass with allow_dirty: {chk_mid}")
        self.assertEqual(chk_mid.touched_files, ("tests/feature/test_new.py",))

        # Once committed, default strict check passes too.
        run_git(["add", "tests/feature/test_new.py"], cwd=claimed.worktree)
        run_git(["commit", "-m", "add nested test"], cwd=claimed.worktree)
        chk_clean = check_task(repo, "T1")
        self.assertTrue(chk_clean.ok)
        self.assertEqual(chk_clean.dirty_worktree_files, ())

    def test_report_carries_claimed_utc_and_duration_on_pass_and_release(self) -> None:
        import json
        from datetime import datetime, timedelta, timezone

        root = self._setup_repo([("T1", "Timed work", "`app/core.py`", "—", "pytest")])
        repo = discover_repo(root)

        claimed = claim_task(repo, "T1", agent="gemini", model="neon")
        # Backdate lock claimed_utc by 2m15s so duration is deterministic & > 0.
        lock_path = repo.lock_for("T1")
        lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
        claimed_ts = (datetime.now(timezone.utc) - timedelta(seconds=135)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        lock_data["claimed_utc"] = claimed_ts
        lock_path.write_text(json.dumps(lock_data), encoding="utf-8")

        (claimed.worktree / "app" / "core.py").write_text("def core():\n    return 11\n", encoding="utf-8")
        run_git(["add", "app/core.py"], cwd=claimed.worktree)
        run_git(["commit", "-m", "leg 1"], cwd=claimed.worktree)
        pass_task(repo, "T1", note="leg 1 done")

        rep1 = read_report(repo, "T1")
        assert rep1 is not None
        self.assertEqual(rep1.meta.get("claimed_utc"), claimed_ts)
        self.assertGreaterEqual(int(rep1.meta.get("duration_seconds", "0")), 130)
        self.assertIn("m", rep1.meta.get("duration", ""))
        self.assertIn("duration:", rep1.body)

        # Resume and release without --note still records timing section in body & frontmatter.
        resumed = claim_task(repo, "T1", agent="codex", model="sol", resume=True)
        (resumed.worktree / "app" / "core.py").write_text("def core():\n    return 22\n", encoding="utf-8")
        run_git(["add", "app/core.py"], cwd=resumed.worktree)
        run_git(["commit", "-m", "leg 2"], cwd=resumed.worktree)
        release_task(repo, "T1")

        rep2 = read_report(repo, "T1")
        assert rep2 is not None
        self.assertEqual(rep2.status, "done")
        self.assertTrue(rep2.meta.get("claimed_utc"))
        self.assertIn("duration_seconds", rep2.meta)
        self.assertIn("duration", rep2.meta)
        self.assertIn("## PASSED", rep2.body)
        self.assertIn("## DONE", rep2.body)

    def test_unborn_repo_gives_clear_error(self) -> None:
        tmp, root = create_temp_git_repo(with_initial_commit=False)
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)
        init_repo(repo)
        repo.board_path.write_text(
            make_board_md([("T1", "Core", "`app/core.py`", "—", "pytest")]),
            encoding="utf-8",
        )
        with self.assertRaises(GitError) as ctx:
            claim_task(repo, "T1")
        self.assertIn("no commits yet", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
