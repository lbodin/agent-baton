# AGENTS.md

> Project-level rules for all coding agents (Claude Code, ChatGPT/Codex, Gemini/Antigravity).

## 1. Source of Truth
- Read the repository's core documentation (`README.md`, `SPEC.md`, `docs/`, etc.) before taking action.
- Run the test suite before reporting completion: `<TEST_COMMAND>`

<!-- baton:start -->
## 2. Multi-Agent Coordination (`agent-baton`)
This repository uses `agent-baton` for race-free parallel work and cross-model handoffs.
Shared coordination state lives at `$(git rev-parse --git-common-dir)/../.handoff` (gitignored, shared across `main` and all linked worktrees). **If that `.handoff/` directory does not exist (e.g. fresh clone or cloud session), this protocol is inactive.** When `.handoff/BOARD.md` is present, it is the active task board for parallel execution (superseding ad-hoc `HANDOFF.md` files for claiming/locking).

1. **Inspect before acting:** Run `baton status` and read `$(git rev-parse --git-common-dir)/../.handoff/BOARD.md`. Workers **never edit `BOARD.md`**.
2. **Claim only via `baton`:** For a manually assigned task, run `baton claim <task-id>` (or `baton claim <task-id> --resume` for a passed task). A worker launched by `baton spawn` starts with its task already claimed. **Never create lock files manually or with `mkdir`, and never run coordinator-only commands (`baton recover`, `baton cleanup`, `baton spawn`).** If a claim fails because the task is locked, partial, done, overlapping, or blocked on `Depends On`, stop and pick another task or ask the user.
3. **Stay strictly inside your worktree and owned files:** Even when launched at `<main-root>`, do **not** edit files or run bare `git` commands on `main`. Use explicit `.worktrees/<task-id>/...` paths and `git -C .worktrees/<task-id> ...` (shells may not persist `cd` across commands) on branch `agent/<task-id>`, modifying **only** the files declared for `<task-id>` in `BOARD.md`. Note that **all gitignored files and directories** (`.venv/`, `.env`, local `data/`, reference checkouts, etc.) exist only in `<main-root>`, not inside `.worktrees/<task-id>/`—consult `BOARD.md`'s **Shared Assets** section and pass explicit `<main-root>/...` paths (never symlink gitignored dirs into a worktree). When running Python tests or scratch scripts with `<main-root>/.venv/bin/python`, set `PYTHONPATH=.` (with cwd inside `.worktrees/<task-id>`) so imports resolve to the worktree's edited package rather than `<main-root>`.
4. **Commit, verify, report, and hand off cleanly:** Commit your changes on `agent/<task-id>`, run `baton check <task-id>` (which rejects uncommitted/untracked files by default; pass `--allow-dirty` only for mid-flight ownership checks) and the test suite, and record your summary/next steps via `baton pass <task-id>` (mid-flight handoff) or `baton release <task-id>` (task complete). Write any detailed report body before running `baton pass` or `baton release` so Baton can preserve the body and add the status header. Workers write **only** their own report (`$(git rev-parse --git-common-dir)/../.handoff/reports/<task-id>.md`).
5. **Never push or merge to `main` without explicit user approval.**
<!-- baton:end -->

## 3. Project-Specific Rules
- *(Add project invariants, hardware/infra rules, licensing rules, etc. here.)*
