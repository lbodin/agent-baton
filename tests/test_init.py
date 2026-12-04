"""Tests for idempotent, non-destructive `baton init` and messy-repo safeguards."""

from __future__ import annotations

import unittest

from agent_baton import BatonError
from agent_baton.git_ops import discover_repo
from agent_baton.init_cmd import END_MARKER, GITIGNORE_HEADER, START_MARKER, init_repo
from tests.helpers import create_temp_git_repo, run_git


class TestBatonInit(unittest.TestCase):
    def test_existing_agents_symlink_and_bare_include_are_idempotent(self) -> None:
        tmp, root = create_temp_git_repo(initial_files={
            "AGENTS.md": "# My instructions\n",
            "GEMINI.md": "@AGENTS.md\n\nKeep this.\n",
        })
        self.addCleanup(tmp.cleanup)
        (root / "CLAUDE.md").symlink_to("AGENTS.md")
        repo = discover_repo(root)

        result = init_repo(repo)
        self.assertIn("CLAUDE.md", result.unchanged)
        self.assertIn("GEMINI.md", result.unchanged)
        agents = (root / "AGENTS.md").read_text()
        self.assertIn("Multi-Agent Coordination", agents)
        self.assertNotIn("@AGENTS.md", agents)
        self.assertTrue((root / "CLAUDE.md").is_symlink())
        self.assertEqual((root / "GEMINI.md").read_text(), "@AGENTS.md\n\nKeep this.\n")

        result = init_repo(repo)
        self.assertEqual((result.created, result.updated), ((), ()))
        self.assertEqual((root / "AGENTS.md").read_text(), agents)

    def test_fresh_repo_init_and_idempotence(self) -> None:
        tmp, root = create_temp_git_repo()
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)

        res1 = init_repo(repo)
        self.assertEqual(
            set(res1.created),
            {"AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore", ".handoff/BOARD.md"},
        )
        self.assertEqual(res1.updated, ())
        self.assertTrue(repo.locks_dir.is_dir())
        self.assertTrue(repo.reports_dir.is_dir())
        self.assertTrue(repo.worktrees_dir.is_dir())
        self.assertFalse((root / ".venv").exists())

        snapshots = {
            name: (root / name).read_text(encoding="utf-8")
            for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore", ".handoff/BOARD.md")
        }

        res2 = init_repo(repo)
        self.assertEqual(res2.created, ())
        self.assertEqual(res2.updated, ())
        for name, before in snapshots.items():
            self.assertEqual((root / name).read_text(encoding="utf-8"), before)

    def test_preserves_existing_instruction_files_gitignore_and_board(self) -> None:
        custom_agents = "# Custom Repo Rules\n\nDo not touch legacy_billing.py.\n"
        custom_claude = "# Existing Claude Config\nKeep PRs tiny.\n"
        custom_gitignore = ".venv/\n__pycache__/\n"
        tmp, root = create_temp_git_repo(
            initial_files={
                "AGENTS.md": custom_agents,
                "CLAUDE.md": custom_claude,
                ".gitignore": custom_gitignore,
                "src/main.py": "print('hi')\n",
            }
        )
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)

        # Pre-existing custom BOARD.md must never be clobbered.
        repo.handoff_dir.mkdir(parents=True, exist_ok=True)
        custom_board = "# Existing Custom Board\nDo not erase me.\n"
        repo.board_path.write_text(custom_board, encoding="utf-8")

        res1 = init_repo(repo)
        self.assertIn("AGENTS.md", res1.updated)
        self.assertIn("CLAUDE.md", res1.updated)
        self.assertIn("GEMINI.md", res1.created)
        self.assertIn(".gitignore", res1.updated)
        self.assertIn(".handoff/BOARD.md", res1.unchanged)

        agents_text = (root / "AGENTS.md").read_text(encoding="utf-8")
        self.assertTrue(agents_text.startswith(custom_agents))
        self.assertIn(START_MARKER, agents_text)
        self.assertIn(END_MARKER, agents_text)
        # Must not inject fake template sections like "## 1. Source of Truth" into existing file.
        self.assertNotIn("## 1. Source of Truth", agents_text)

        claude_text = (root / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertTrue(claude_text.startswith(custom_claude))
        self.assertIn("@AGENTS.md", claude_text)

        gitignore_text = (root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".venv/", gitignore_text)
        self.assertIn(f"\n\n{GITIGNORE_HEADER}\n.handoff/\n.worktrees/\n", gitignore_text)

        self.assertEqual(repo.board_path.read_text(encoding="utf-8"), custom_board)

        # Running init a second time is a strict no-op.
        res2 = init_repo(repo)
        self.assertEqual(res2.created, ())
        self.assertEqual(res2.updated, ())

    def test_updates_stale_delimited_block_in_place(self) -> None:
        initial = (
            "# My Repo\n\n"
            f"{START_MARKER}\nOLD PROTOCOL\n{END_MARKER}\n\n"
            "## Footer\nKeep this.\n"
        )
        tmp, root = create_temp_git_repo(initial_files={"AGENTS.md": initial})
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)

        res = init_repo(repo)
        self.assertIn("AGENTS.md", res.updated)
        after = (root / "AGENTS.md").read_text(encoding="utf-8")
        self.assertTrue(after.startswith("# My Repo\n\n"))
        self.assertTrue(after.endswith("\n\n## Footer\nKeep this.\n"))
        self.assertNotIn("OLD PROTOCOL", after)
        self.assertIn("agent-baton", after)

    def test_refuses_broken_delimiter_markers(self) -> None:
        tmp, root = create_temp_git_repo(
            initial_files={"AGENTS.md": f"# Broken\n{START_MARKER}\nmissing end\n"}
        )
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)

        with self.assertRaises(BatonError):
            init_repo(repo)

    def test_messy_repo_warnings_legacy_handoff_and_tracked_handoff(self) -> None:
        tmp, root = create_temp_git_repo(
            initial_files={
                "HANDOFF.md": "# Legacy Handoff\nKeep untouched.\n",
                ".handoff/old.txt": "tracked file\n",
            }
        )
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)

        res = init_repo(repo)
        joined = "\n".join(res.warnings)
        self.assertIn("HANDOFF.md", joined)
        self.assertIn("git rm --cached -r .handoff .worktrees", joined)
        self.assertEqual(
            (root / "HANDOFF.md").read_text(encoding="utf-8"),
            "# Legacy Handoff\nKeep untouched.\n",
        )

    def test_init_detects_ignored_assets_rsync_note_and_dockerignore(self) -> None:
        tmp, root = create_temp_git_repo(
            initial_files={
                ".gitignore": "# Third-party reference checkouts\nreference/\ndata/\n.venv/\n",
                ".dockerignore": "__pycache__/\n",
                "README.md": "# Repo\n",
            }
        )
        self.addCleanup(tmp.cleanup)
        # Create local gitignored directories absent from worktrees.
        (root / "data").mkdir()
        (root / "data" / "sample.bin").write_text("x", encoding="utf-8")
        (root / "reference" / "isoworld").mkdir(parents=True)
        (root / "reference" / "isoworld" / "lib.py").write_text("x=1\n", encoding="utf-8")

        repo = discover_repo(root)
        res = init_repo(repo)

        # .gitignore gets a clean blank line + dedicated header separate from user's comment.
        gi = (root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(f".venv/\n\n{GITIGNORE_HEADER}\n.handoff/\n.worktrees/\n", gi)

        # Warnings flag .dockerignore missing .worktrees/.handoff.
        self.assertTrue(any(".dockerignore" in w for w in res.warnings), res.warnings)

        # Notes remind about rsync/deploy excludes AND report detected local ignored assets.
        notes_joined = "\n".join(res.notes)
        self.assertIn("rsync", notes_joined)
        self.assertIn("data/", notes_joined)
        self.assertIn("reference/", notes_joined)


if __name__ == "__main__":
    unittest.main()
