---
name: baton-coordinator
description: Coordinate parallel multi-agent tasks with agent-baton: decompose work into disjoint file ownership in .handoff/BOARD.md, propose a balanced allocation across verified profiles in ~/.config/agent-baton/roster.json (human-in-the-loop gate), launch waves via baton spawn, and supervise handoffs and merges. Operator/coordinator sessions only—never install into target repos for workers.
---

# `baton-coordinator` — Multi-Lab Task Allocation & Wave Supervision

Use this skill when acting as the **coordinator** planning, allocating, launching, or merging parallel tasks in a repository that uses `agent-baton`.

> **Hard boundaries:**
> - **Never** write `.handoff/BOARD.md` or call `baton spawn` without explicit user sign-off on the task split and profile allocation.
> - **Never** run `git merge` or `git push` on `main` without explicit user approval.
> - **Default after launching a wave is to STOP** and return control to the user (enter watch mode only when the user explicitly asks to watch).

---

## Phase 1: Preflight

Before proposing any tasks or profile assignments, run:

```bash
baton status --coordinator
baton roster --json
baton roster --check --json
```

Verify and note:
1. **Repo hygiene:** Is `main` clean? Are there leftover `ACTIVE`, `PARTIAL`, `PASSED`, or `DONE_UNMERGED` tasks that need attention first? If `.handoff/` does not exist yet, propose running `baton init` and committing `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, and `.gitignore`.
2. **Healthy enabled profiles:** Filter to profiles where `enabled == true` and `ok == true` from `baton roster --check --json`. Never propose a disabled or broken profile without calling it out; flag any stale `verified_utc` warnings.
3. **Gitignored local assets:** Inspect the repo for gitignored inputs that will be **absent inside `.worktrees/<id>/`** (`.venv/`, `.env`, `data/`, `reference/`, etc.) so you can record their exact `<main-root>/...` paths under `Shared Assets` in `BOARD.md`.

---

## Phase 2: Disjoint Decomposition

Break the milestone into parallelizable tasks (`T1`, `T2`, ...):
1. **Vertical slices with dedicated test files:** Give each task its own module(s) and per-feature test file (`tests/test_<feature>.py`) rather than appending to a monolithic test file.
2. **Isolate shared glue:** If multiple tasks touch a shared CLI entrypoint, router, or `__init__.py`, either assign it cleanly to one task or split integration into a small follow-up task with `Depends On: T1, T2, ...`.
3. **Separate writes from read-only imports:**
   - Two tasks writing the same file → serialize via `Depends On`.
   - Task A importing/reading a file owned by concurrent Task B (additive-only edits) → keep them parallel and declare `- **Reads:** \`path/to/file.py\`` under `### <ID>` (or a `Reads` table column) so `baton check --board` surfaces the interface boundary cleanly.
4. **Scannable table, detailed briefs:** Keep `Acceptance Check` short in the summary table (`see T1 details`) and put full self-contained commands under `## Task Details`, always using `PYTHONPATH=.` and explicit `<main-root>/.venv/bin/python` + `<main-root>/...` paths for gitignored assets.

---

## Phase 3: Fluid Allocation Proposal (Mandatory Human Gate)

Before editing `BOARD.md` or spawning anything, present a **Preset Allocation Proposal** to the user:

1. **Task & Wave Table:**
   - Task ID, wave (`Wave 1` unblocked vs. `Wave 2` blocked by `Depends On`), exclusive owned files, optional `Reads`, and complexity/risk (`medium` vs. `high`).
2. **Recommended Profile Allocation:**
   - Assign each Wave 1 task to an enabled, verified profile from `roster.json` balancing three signals:
     1. **Quota spread across labs:** Distribute parallel tasks across available labs (Claude / Codex / Antigravity) rather than concentrating all tasks on one subscription unless the user prefers otherwise.
     2. **Effort matched to complexity:** Use `medium` profiles for bounded/well-specified tasks and `high` profiles for ambiguous, multi-file, or tricky design work.
     3. **Operator `strengths` & `notes`:** Honor any `strengths`, personal benchmarks, or sandbox caveats recorded in `roster.json` (e.g., Codex `--add-dir .git` with network blocked; Antigravity `settings.json` / `BypassSandbox` trade-off).
   - Give a concise 1-line rationale per assignment.
3. **Invite fluid overrides:** Explicitly ask the user to approve as-is or adjust with a quick instruction (e.g., *"approve as-is"*, *"swap `T2 -> sol-high`"*, *"skip claude today"*, *"drop T1 to medium"*, *"launch and watch"*).

**Stop and wait for user approval before proceeding to Phase 4.**

---

## Phase 4: Launch, Optional Watch & Merge Gate

Once the user approves the split and allocation:

1. **Write & validate the board:**
   - Populate `.handoff/BOARD.md` (including `Base branch / commit: <base-branch> @ <short-sha>`, `## Tasks`, `## Task Details`, and `## Shared Assets`).
   - Run `baton check --board`. Fix any ownership or dependency errors before launching; note any additive-only `Reads` warnings.
2. **Launch Wave 1:**
   - Optionally spot-check argv with `baton spawn <id> --profile <name> --dry-run`.
   - Launch each Wave 1 task via:
     ```bash
     baton spawn <id> --profile <name> --background
     ```
   - Baton claims the task and prepares its worktree before launch. The worker starts on that claim.
   - Report the spawned profile, PID, and `.handoff/logs/<id>.log` path for every task, plus `baton status --coordinator`.
3. **Stop by default (unless the user asked to watch):**
   - **Default:** End your turn cleanly so no coordinator tokens are burned waiting.
   - **Optional watch mode** (only if the user explicitly requested watching): use periodic check-ins (e.g., scheduled/timer wakeups—never a busy shell `sleep` loop) running `baton status --coordinator` and tailing `.handoff/logs/<id>.log` when a task stalls.
4. **Handoffs, verification & merges:**
   - If a worker hits quota or stops mid-flight (`PASSED` or dead `ACTIVE` requiring `baton recover <id> --abandon --reason "..."`), recommend a **fresh-eyes handoff** to a different enabled lab/profile via `baton spawn <id> --resume --profile <other-profile> --background` (ask before resuming if not in watch mode).
   - When tasks reach `DONE_UNMERGED`: run `baton check <id>` (strict clean-worktree + ownership check), summarize `.handoff/reports/<id>.md` (including `duration`), and present the `[COORDINATOR ONLY]` merge commands from `baton status --coordinator` for explicit user approval.
   - Preserve released commit ancestry with a fast-forward or `--no-ff` merge. Squash and rebase merges can replace the SHA recorded in the report and leave dependents blocked. Investigate any warning that a branch moved after release.
   - After approved merges and `baton cleanup <id>`, repeat Phase 3/4 for any newly unblocked `Depends On` wave.
