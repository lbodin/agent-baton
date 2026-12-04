# Active Handoff Board

- **Milestone:** `<milestone-name>`
- **Base branch / commit:** `<base-branch>` @ `<short-sha>`
- **Coordinator note:** Workers read this file only—do not edit `BOARD.md`. State transitions (`passed`, `done`) and commit SHAs are written by `baton pass` / `baton release` to `.handoff/reports/<task-id>.md`.

---

## Tasks (Disjoint File Ownership)

| ID | Summary | Exclusive Owned Files | Depends On | Acceptance Check |
|---|---|---|---|---|
| `T1` | `<short description>` | `path/to/new_module.py`, `tests/test_t1.py` | — | `see T1 details` |
| `T2` | `<short description>` | `path/to/other_module.py`, `tests/test_t2.py` | — | `see T2 details` |

*Rules enforced by `baton`:*
- *Owned paths across tasks eligible to run concurrently must be disjoint (checked by `baton check --board` and `baton claim`, including directory prefixes). When two tasks must touch a shared file, serialize them via `Depends On` or add a small follow-up wiring task.*
- *Optional read-only inputs: declare either a `Reads` / `Read-Only Inputs` table column or `- **Reads:** \`path/to/file.py\`` under `## Task Details`. `baton check --board` surfaces an additive-only warning (without failing ownership) when a task reads a file modified by a concurrent task without `Depends On`.*
- *A task with `Depends On: T1` may only be claimed once `T1`'s report has `status: done` **and** `T1`'s commit is an ancestor of the live base branch (`git merge-base --is-ancestor`).*
- *Keep table cells scannable: put long acceptance commands (especially with `PYTHONPATH=.` and `<main-root>/...` paths) under `## Task Details` below.*

---

## Task Details

### `T1` — `<Title>`
- **Goal:** ...
- **Reads:** —
- **Constraints / Spec refs:** ...
- **Acceptance:** `PYTHONPATH=. <main-root>/.venv/bin/python -m pytest tests/test_t1.py`
- **Done when:** ...

### `T2` — `<Title>`
- **Goal:** ...
- **Reads:** —
- **Constraints / Spec refs:** ...
- **Acceptance:** `PYTHONPATH=. <main-root>/.venv/bin/python -m pytest tests/test_t2.py`
- **Done when:** ...

---

## Shared Assets (Absent from Linked Worktrees — Use `<main-root>/...` Paths, Never Symlink)
*Git worktrees check out tracked files only. Every gitignored directory/file below exists ONLY in `<main-root>` and will be missing inside `.worktrees/<task-id>/`—pass explicit absolute paths (or env vars) in tests and acceptance commands:*
- Virtualenv: `<main-root>/.venv/bin/python`
- Local data / fixtures: `<main-root>/data/`
- Third-party reference checkouts: `<main-root>/reference/...`
- Local env / secrets: `<main-root>/.env`
