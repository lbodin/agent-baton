# AGENTS.md — `agent-baton`

- Read `README.md` (including §0 **3-Lab Launch-CWD & Sandbox Smoke Test** and **Design Rationale, Invariants & Sandbox Notes**) before making changes.
- Keep `agent-baton` **zero-dependency** (Python 3 standard library only—no pip packages, no daemons, no databases).
- Preserve all core invariants in `README.md` (`git rev-parse --git-common-dir`, CLI-only `os.link` atomic locking with partial-claim detection, durable report status headers + git-verified `Depends On`, two-level disjoint ownership checks, idempotent/non-destructive `baton init`, no `.venv` symlinks, gitignored `.handoff/` and `.worktrees/`).
- Keep `README.md`'s two-half split: concise requirements/install and quickstart on top, design rationale, invariants, and sandbox notes on the bottom.
- Write unit tests using real temporary git repos + worktrees covering: concurrent claim races, interrupted partial claim + recovery, overlapping board ownership, out-of-scope branch diffs, unmerged `Depends On` rejection, and idempotent `baton init` on repos with existing instruction files.
- Ask before pushing to any remote.
