"""Tests for BOARD.md parsing, path normalization, overlap checks, and dependency DAG."""

from __future__ import annotations

import unittest

from agent_baton import BoardError
from agent_baton.board import (
    find_read_write_warnings,
    parse_board_text,
    paths_overlap,
    validate_board,
)
from tests.helpers import make_board_md


class TestBoardParsingAndValidation(unittest.TestCase):
    def test_valid_disjoint_board(self) -> None:
        md = make_board_md(
            [
                ("T1", "Task 1", "`pipeline/metrics.py`, `tests/test_metrics.py`", "—", "pytest tests/test_metrics.py"),
                ("T2", "Task 2", "`pipeline/planner.py`, `tests/test_planner.py`", "—", "pytest tests/test_planner.py"),
                ("T3", "Task 3", "`pipeline/cli.py`", "`T1`, `T2`", "pytest tests/test_cli.py"),
            ],
            base_branch="develop",
        )
        board = parse_board_text(md)
        self.assertEqual(board.base_branch, "develop")
        self.assertEqual([t.task_id for t in board.tasks], ["T1", "T2", "T3"])
        self.assertEqual(board.tasks_by_id["T3"].depends_on, ("T1", "T2"))
        self.assertEqual(validate_board(board), [])

    def test_exact_and_directory_prefix_overlaps_detected(self) -> None:
        self.assertTrue(paths_overlap("pipeline", "pipeline/cli.py"))
        self.assertTrue(paths_overlap("pipeline/cli.py", "pipeline"))
        self.assertFalse(paths_overlap("pipeline", "pipeline2/cli.py"))

        md = make_board_md(
            [
                ("T1", "Dir owner", "`pipeline/`", "—", "pytest"),
                ("T2", "File inside dir", "`pipeline/cli.py`", "—", "pytest"),
            ]
        )
        board = parse_board_text(md)
        errors = validate_board(board)
        self.assertEqual(len(errors), 1)
        self.assertIn("T1", errors[0])
        self.assertIn("T2", errors[0])

    def test_serialized_tasks_via_depends_on_may_share_file(self) -> None:
        md = make_board_md(
            [
                ("T1", "First edit", "`pipeline/cli.py`", "—", "pytest"),
                ("T2", "Follow-up edit", "`pipeline/cli.py`, `tests/test_cli.py`", "`T1`", "pytest"),
            ]
        )
        board = parse_board_text(md)
        self.assertEqual(validate_board(board), [])

    def test_unknown_dependency_and_cycle_detected(self) -> None:
        md = make_board_md(
            [
                ("T1", "A", "`a.py`", "`T2`", "pytest"),
                ("T2", "B", "`b.py`", "`T1`", "pytest"),
                ("T3", "C", "`c.py`", "`T99`", "pytest"),
            ]
        )
        board = parse_board_text(md)
        errors = validate_board(board)
        joined = "\n".join(errors)
        self.assertIn("Dependency cycle", joined)
        self.assertIn("unknown task 'T99'", joined)

    def test_malformed_rows_and_forbidden_paths_fail_loudly(self) -> None:
        # Unescaped pipe inside a cell changes column count.
        bad_pipe = (
            "## Tasks\n\n"
            "| ID | Summary | Exclusive Owned Files | Depends On | Acceptance Check |\n"
            "|---|---|---|---|---|\n"
            "| `T1` | bad | `a.py` | — | `pytest | tail` |\n"
        )
        with self.assertRaises(BoardError):
            parse_board_text(bad_pipe)

        # Escaped pipe is accepted cleanly.
        good_pipe = bad_pipe.replace("pytest | tail", r"pytest \| tail")
        board = parse_board_text(good_pipe)
        self.assertEqual(board.tasks_by_id["T1"].acceptance_check, "pytest | tail")

        # Forbidden paths: parent traversal, absolute, glob, .git/.handoff.
        for bad_path in ("../escape.py", "/etc/passwd", "src/*.py", ".git/config", ".handoff/BOARD.md"):
            md = make_board_md([("T1", "bad", f"`{bad_path}`", "—", "pytest")])
            with self.assertRaises(BoardError, msg=f"Should reject {bad_path}"):
                parse_board_text(md)

    def test_duplicate_task_ids_rejected(self) -> None:
        md = make_board_md(
            [
                ("T1", "First", "`a.py`", "—", "pytest"),
                ("T1", "Duplicate", "`b.py`", "—", "pytest"),
            ]
        )
        with self.assertRaises(BoardError):
            parse_board_text(md)

    def test_base_commit_hint_parsing(self) -> None:
        md_sha = (
            "# Active Handoff Board\n"
            "- **Base branch / commit:** `main` @ `a1b2c3d`\n\n"
            "## Tasks\n\n"
            "| ID | Summary | Exclusive Owned Files | Depends On |\n"
            "|---|---|---|---|\n"
            "| `T1` | Work | `a.py` | — |\n"
        )
        board = parse_board_text(md_sha)
        self.assertEqual(board.base_branch, "main")
        self.assertEqual(board.base_commit_hint, "a1b2c3d")

        # Placeholder `<short-sha>` or `HEAD` yields None.
        md_placeholder = md_sha.replace("`a1b2c3d`", "`<short-sha>`")
        self.assertIsNone(parse_board_text(md_placeholder).base_commit_hint)

    def test_optional_read_only_inputs_column_and_warnings(self) -> None:
        md = (
            "## Tasks\n\n"
            "| ID | Summary | Exclusive Owned Files | Read-Only Inputs | Depends On |\n"
            "|---|---|---|---|---|\n"
            "| `T1` | Bench | `bench.py` | `pipeline/metrics.py` | — |\n"
            "| `T2` | Metrics | `pipeline/metrics.py` | — | — |\n"
            "| `T3` | Consumer | `consumer.py` | `pipeline/metrics.py` | `T2` |\n"
        )
        board = parse_board_text(md)
        self.assertEqual(validate_board(board), [])
        self.assertEqual(board.tasks_by_id["T1"].reads, ("pipeline/metrics.py",))

        warnings = find_read_write_warnings(board)
        # Concurrent T1 (reads) vs T2 (writes) produces a warning; serialized T3 vs T2 does not.
        self.assertEqual(len(warnings), 1)
        self.assertIn("T1", warnings[0])
        self.assertIn("T2", warnings[0])
        self.assertIn("Additive-only", warnings[0])

    def test_detail_section_reads_bullet_parsed_without_table_column(self) -> None:
        md = (
            "## Tasks\n\n"
            "| ID | Summary | Exclusive Owned Files | Depends On |\n"
            "|---|---|---|---|\n"
            "| `T1` | Bench | `bench.py` | — |\n"
            "| `T2` | Metrics | `pipeline/metrics.py` | — |\n\n"
            "## Task Details\n\n"
            "### `T1` — Benchmark\n"
            "- **Goal:** Run benchmark\n"
            "- **Reads:** `pipeline/metrics.py`\n"
        )
        board = parse_board_text(md)
        self.assertEqual(validate_board(board), [])
        self.assertEqual(board.tasks_by_id["T1"].reads, ("pipeline/metrics.py",))
        warnings = find_read_write_warnings(board)
        self.assertEqual(len(warnings), 1)
        self.assertIn("T1", warnings[0])
        self.assertIn("T2", warnings[0])

        legacy = md.replace(
            "- **Reads:** `pipeline/metrics.py`",
            "- **Reads:** *(optional — comma-separated read-only paths)*",
        )
        self.assertEqual(parse_board_text(legacy).tasks_by_id["T1"].reads, ())


if __name__ == "__main__":
    unittest.main()
