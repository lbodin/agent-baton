# agent-baton (`baton`)

Lightweight, zero-dependency task locking, worktree isolation, and clean handoffs for running coding agents from multiple labs (**Claude Code**, **ChatGPT/Codex**, and **Gemini/Antigravity**) in the same git repository without race conditions.

> **Status:** `v0.3.0`. The core claim/pass/release workflow was tested in a live 3-lab dogfood run on a private Python project (4 parallel tasks across Claude, Codex, and Gemini including a mid-flight handoff: 0 merge conflicts, 83/83 tests passing, clean `main`). `v1.0.0` is planned after live-dogfooding `baton spawn` and the `baton-coordinator` skill. The bottom half of this README holds design rationale, invariants, and per-lab sandbox notes.

---

## Requirements & Install

- **OS:** macOS or Linux (POSIX; locking relies on `link(2)` and advisory file locks).
- **Python:** 3.9+ standard library only. No pip packages, daemons, or databases.
- **Git:** with `git worktree` support.

```bash
git clone <repo-url> agent-baton
cd agent-baton
./scripts/install.sh                # symlinks ~/.local/bin/baton and ~/.local/bin/git-baton
./scripts/install.sh --with-skill   # optional: also links the machine-local coordinator skill
```

Make sure `~/.local/bin` is on your `PATH`.

## Quickstart

```bash
# 1. Initialize a target git repository (idempotent; preserves existing AGENTS/CLAUDE/GEMINI files;
#    adds .handoff/ and .worktrees/ to .gitignore). Commit these files so worktrees inherit them.
baton init

# 2. Populate .handoff/BOARD.md with disjoint tasks (T1, T2, ...), then verify board disjointness
baton check --board

# 3. Inspect active tasks, locks, partial claims, worktrees, and report states
#    (use --coordinator to view COORDINATOR ONLY merge/recovery/cleanup commands)
baton status
baton status --coordinator

# 4. Atomically claim an unclaimed task into a dedicated worktree (checks Depends On & ownership)
baton claim T1 --agent claude --model opus

# 5. Hand a task off mid-flight (writes `status: passed` + timing to report, releases lock, keeps worktree)
baton pass T1 --note "Core parser done; edge-case tests remaining"

# 6. Pick up a passed task in another agent/model session
baton claim T1 --resume --agent gemini --model pro

# 7. Verify a worktree is clean AND its branch only touched files declared in BOARD.md
#    (pass --allow-dirty for a mid-flight ownership check before committing)
baton check T1

# 8. Mark task complete after committing task work (writes `status: done`, commit SHA, and elapsed duration, releases lock)
#    and prune merged worktrees after the coordinator merges
baton release T1
baton cleanup

# 9. (Operator / Coordinator) Manage machine-local CLI profiles (~/.config/agent-baton/roster.json)
#    and launch verified headless workers after approval
baton roster --init
baton roster --check
baton spawn T1 --profile opus-5.5-high --dry-run
baton spawn T1 --profile opus-5.5-high --background
```

## Target Repository Layout

Files **committed** in a project initialized with `baton init`:

```text
<project-repo>/
├── AGENTS.md           # Canonical agent instructions + delimited baton protocol block
├── CLAUDE.md           # Auto-loads AGENTS.md at launch (@AGENTS.md)
├── GEMINI.md           # Auto-loads AGENTS.md for Gemini CLI (@AGENTS.md)
└── .gitignore          # Includes .handoff/ and .worktrees/
```

Files **gitignored** (ephemeral operational state—never pollutes project git history):

```text
<project-repo>/
├── .handoff/
│   ├── BOARD.md                 # Coordinator-owned task list & file ownership (workers read-only)
│   ├── locks/
│   │   └── <task-id>.lock       # Atomic link(2) JSON lock file (phase: claiming -> active)
│   ├── logs/
│   │   └── <task-id>.log        # Headless worker output from `baton spawn`
│   └── reports/
│       └── <task-id>.md         # Per-task report with status, commit SHA, and timing header
└── .worktrees/
    └── <task-id>/               # Linked git worktree on branch agent/<task-id>
```

## Repo Contents

- `README.md` — this doc (quickstart + design spec & sandbox notes below)
- `LICENSE` — MIT
- `AGENTS.md` / `CLAUDE.md` / `GEMINI.md` — conventions for developing `agent-baton` itself
- `bin/baton` — executable zero-dependency Python 3.9+ CLI entrypoint
- `agent_baton/` — stdlib-only Python implementation package (`cli`, `state`, `board`, `git_ops`, `init_cmd`, `roster`)
- `scripts/install.sh` — idempotent symlink installer (`~/.local/bin/baton` + `git-baton`; pass `--with-skill` to also symlink the machine-local coordinator skill)
- `skills/baton-coordinator/SKILL.md` — optional machine-local operator skill for decomposing tasks, proposing balanced roster allocations (with a mandatory human gate), and supervising waves (never installed into target repos for workers)
- `templates/` — starter templates installed by `baton init` / `baton roster --init`:
  - `templates/AGENTS.md`
  - `templates/CLAUDE.md`
  - `templates/GEMINI.md`
  - `templates/BOARD.md`
  - `templates/roster.example.json`
- `tests/` — `unittest` suite on real temporary git repos + worktrees

---

## Design Rationale, Invariants & Sandbox Notes

### 0. Verified 3-Lab Launch-CWD & Sandbox Smoke Test
Before coding the CLI, we ran a live 3-lab smoke test (**Claude Code**, **Codex**, and **Antigravity**) in a real non-`/tmp` scratch git repo (`~/baton-smoke`, avoiding `/tmp` sandbox allowlists) covering `AGENTS.md` discovery → `os.link` lock → edit in `.worktrees/<id>` → `git commit` → report write to `.handoff/reports/<id>.md`:

| Lab | Mode B (`cwd = .worktrees/<id>`) | Mode A (`cwd = <main-root>`) | Observed Sandbox Behavior |
|---|---|---|---|
| **Claude Code** | **PASS** (all 5 steps; `AGENTS.md` auto-loaded via `@AGENTS.md`) | **PASS** | Works cleanly in both Mode A and Mode B. |
| **Codex** (`workspace-write`) | **FAIL** (`.handoff/locks`, `.handoff/reports`, and `.git/worktrees/.../index.lock` all `Operation not permitted`) | **4.5/5 PASS** (all `.handoff/` locks/reports + `.worktrees/<id>` edits succeeded; `main` stayed clean) | `workspace-write` protects `.git/` as read-only even in Mode A; git mutations (`add`/`commit`/`worktree`) use Codex's normal approval flow. Mode B blocks *everything* outside `.worktrees/<id>`. |
| **Antigravity** (standard sandbox) | **FAIL** (parent paths outside active workspace return `Operation not permitted`) | **PASS** (all 5 steps inside standard sandbox; `main` stayed clean) | Mode A is required for frictionless standard-sandbox operation. |

**Locked launch model: Mode A (`cwd` / workspace = `<main-root>`), with worktree-agnostic `baton` commands.**
- Agents launch at `<main-root>` so `.worktrees/`, `.handoff/`, `.git/`, and shared `.venv/` sit inside one workspace root.
- `AGENTS.md` enforces explicit `.worktrees/<task-id>/` paths and `git -C .worktrees/<task-id>` (since agent shells may not persist `cd` across calls).
- `baton` still resolves `.handoff/` and `.worktrees/` via `git rev-parse --git-common-dir`, so Mode B also works seamlessly (e.g., in Claude Code) and `baton check`/`pass`/`release` guard against accidental edits leaking onto `<main-root>`.
- Verified macOS `/usr/bin/python3` in non-interactive sandboxed shells is **Python 3.9.6**—`baton` targets Python 3.9+ stdlib compatibility.

#### Per-Lab Sandbox & Path Gotchas (Observed in Live Dogfood Run)
- **Codex (`workspace-write`):** Protects `<main-root>/.git/` as read-only by default (`git worktree add` fails exit `255` and `git add` fails on `.git/worktrees/<id>/index.lock: Operation not permitted`). `baton spawn` creates the worktree before launch. Commit operations still need write access to Git metadata. Granting `--add-dir <main-root>/.git` with `-s workspace-write` also exposes repository settings and hooks to the worker. Use that grant only for trusted workers, and review repository-local Git settings and hooks before running coordinator Git commands. Baton uses command-line overrides for hooks and fsmonitor in its Git subprocesses and generated merge commands. Keep `$HOME/.local/bin` and the directory holding Node (`/opt/homebrew/bin` on Apple Silicon macOS; usually `/usr/local/bin` or `/usr/bin` on Linux) on `PATH` so the worker can find Baton and Node.
- **Antigravity (`agy --sandbox` & headless `agy -p`):**
  - `agy --sandbox` blocks `~/.local/bin/baton` (because the symlink resolves to `/path/to/agent-baton/bin/baton` outside the active workspace) and blocks `.git/worktrees/*/index.lock` when launched from a worktree.
  - Keep the standard sandbox by allowing the agent-baton checkout as an additional workspace path where supported, or install the standalone package, launcher, and templates in a location the sandbox can read. `BypassSandbox` removes filesystem and network isolation.
  - Before headless `agy` runs, inspect `~/.gemini/antigravity-cli/settings.json` to confirm default approval/sandbox mode and avoid unexpected interactive prompts or warnings (e.g. `agy --mode auto`). Note that `agy`'s `-p` takes the prompt as its value, so put `--model` and `--mode auto` before `-p={prompt}` with `"prompt_mode": "placeholder"` in `roster.json` (otherwise `-p` swallows `--model`).
- **Python editable installs & `PYTHONPATH=.` in worktrees:** When invoking `<main-root>/.venv/bin/python` or external/scratchpad scripts against a worktree's package, an editable install in `<main-root>/.venv` points at `<main-root>`, *not* `.worktrees/<id>`. Always run with `PYTHONPATH=.` inside `.worktrees/<id>` (or `PYTHONPATH=.worktrees/<id>`) so Python imports the worktree's modified code instead of silently testing unmodified `main`.
- **Operator roster:** Put verified binary paths, model IDs, effort, and sandbox options in `~/.config/agent-baton/roster.json`. The CLI uses this account-owned file for spawn and executable version probes. `baton roster --roster <path>` can list another file. Move any legacy `sandbox_flags` into `headless_args` in CLI order. Review coordinator launch commands through your agent's approval flow. The `BATON_WORKER` marker blocks coordinator commands through Baton and relies on the surrounding sandbox to enforce process and filesystem permissions.

### 1. Problem Statement
When splitting work across agents from different labs (**Claude**, **ChatGPT/Codex**, **Gemini/Antigravity**) in one local repository, naive `HANDOFF.md` workflows break down in three predictable ways:

1. **Shared working-tree clobbering:** Two concurrent agents editing files in the same directory overwrite each other, pollute `git diff`/`git add`, and break each other's test runs.
2. **Handoff-file read-modify-write races:** Two agents updating a single shared `HANDOFF.md` silently clobber each other's claim or status updates.
3. **Merge conflicts on shared files:** Even on separate branches, parallel agents piling tests into one monolithic test file or editing a shared CLI entrypoint collide at merge time.

`agent-baton` prevents all three with git-native primitives and POSIX filesystem atomicity—zero daemons, zero databases, zero external dependencies.

### 2. Core Invariants (Do Not Accidentally Simplify Away)

1. **Workspace-internal `.worktrees/<task-id>` (verified in §0 3-lab smoke test):**
   - Placing linked worktrees inside a gitignored `.worktrees/` directory under `<main-root>` keeps `.worktrees/`, `.handoff/`, `.git/`, and shared assets inside one workspace root (Mode A) while keeping `git status` on `main` clean.
2. **Always resolve `.handoff/` via `git rev-parse --git-common-dir` (never `--show-toplevel`):**
   - Inside a linked git worktree, `git rev-parse --show-toplevel` returns the *worktree* path (which has no `.handoff/`), whereas `git rev-parse --git-common-dir` returns `<main-repo>/.git`.
   - Resolving `<common-dir>/../.handoff` guarantees that `main` and every linked worktree see the **exact same** `BOARD.md`, `locks/`, and `reports/`.
3. **CLI-only atomic locking via `os.link` (zero ownerless-lock window) + partial-claim detection:**
   - **Never allow raw `mkdir` fallback:** empirically verified that `mkdir .handoff/locks/T1.lock` inside a worktree fails with `ENOENT` (exit `1`, indistinguishable from a held lock), and `mkdir -p` exits `0` on an already-held lock. `baton` is the only sanctioned claim path.
   - **Zero-window publish:** `baton claim` writes complete lock JSON (`agent`, `model`, `branch`, `worktree`, `claimed_utc`, `phase: "claiming"`) to `.handoff/locks/.tmp.<uuid>`, fsyncs, then atomically publishes it with `os.link(tmp, ".handoff/locks/<task-id>.lock")` and unlinks `tmp`. On APFS/POSIX, `link(2)` is kernel-atomic and fails with `EEXIST` if any lock already exists—never overwriting an existing lock and never exposing an empty/ownerless lock.
   - A per-task advisory file lock serializes Baton mutations. A unique claim ID ties activation to the original publication, even after coordinator recovery and a second claim.
   - **No `pid` field:** `baton claim` exits immediately, so its PID says nothing about agent liveness.
   - **Interrupted-claim recovery:** after `git worktree add` succeeds, `baton claim` atomically replaces the lock file with `phase: "active"`. If `claim` is interrupted between lock creation and worktree creation, `baton status` flags the task as `PARTIAL` (lock in `claiming` phase or missing worktree) so the coordinator can inspect and recover it cleanly.
4. **One writer per file + explicit durable task state + git-verified `Depends On`:**
   - `.handoff/BOARD.md` is **coordinator/human-owned** and read-only for worker agents.
   - Each worker writes **only** to `.handoff/reports/<task-id>.md`.
   - Because releasing a lock would otherwise erase the difference between *unclaimed*, *passed (WIP)*, and *done*, `baton pass` and `baton release` write a machine-readable header at the top of `.handoff/reports/<task-id>.md`:
     ```yaml
     ---
     task: T1
     status: passed   # or: done
     branch: agent/T1
     commit: <full-sha>
     claimed_utc: <iso-8601>
     updated_utc: <iso-8601>
     duration_seconds: 195
     duration: 3m15s
     ---
     ```
   - `baton release` requires task commits ahead of the effective base. `baton pass` can hand off an investigation before committing.
   - `baton claim <id>` enforces state transitions:
     - Refuses `status: done`.
     - Requires `--resume` for `status: passed` (reattaches to existing branch/worktree).
     - For every predecessor `P` in `Depends On`: requires `P`'s report to have `status: done` **and** verifies `git merge-base --is-ancestor <P.commit> <base-commit>` so a dependent task cannot branch off `main` before its predecessor is actually merged.
5. **Two-level disjoint file ownership (board-level + branch-diff):**
   - Every task in `BOARD.md` declares an explicit list of owned file paths (preferring per-feature test files like `tests/test_<feature>.py` over appending to a monolithic test file).
   - **Before work starts:** `baton check --board` and `baton claim` verify that a task's declared paths do not intersect (exact match or directory-prefix containment, e.g. `pipeline/` vs `pipeline/cli.py`) any other currently locked or concurrently eligible task's paths.
   - **Before merge:** `baton check <task-id>` verifies that the worktree has no uncommitted/untracked changes (unless `--allow-dirty` is explicitly passed for a mid-flight check) and that `git diff --no-renames --name-only <base>...HEAD` stays strictly within the task's own declared paths. Optional read-only dependencies (`Reads` column or `- **Reads:**` bullet under `## Task Details`) surface additive-only warnings on `baton check --board` without blocking disjoint ownership.
6. **Cross-lab auto-discovery + idempotent, non-destructive `baton init`:**
   - `AGENTS.md` is the canonical repo instruction file.
   - `CLAUDE.md` and `GEMINI.md` each contain `@AGENTS.md` so Claude Code and Gemini CLI auto-load the canonical rules at launch without drift.
   - `baton init` must preserve existing content in `AGENTS.md`, `CLAUDE.md`, and `GEMINI.md`, inserting/updating only a delimited `<!-- baton:start --> ... <!-- baton:end -->` section so running `baton init` twice is a strict no-op.
   - The installed block states that the baton protocol is **inactive when `.handoff/` is absent** (fresh clones, CI, cloud sessions).
   - `baton init` reminds the user to commit the generated/updated instruction files so linked worktrees inherit them.
7. **Gitignored ephemeral state (and external sync excludes):**
   - `.handoff/` and `.worktrees/` stay gitignored (appended under a dedicated `# agent-baton` header by `baton init`). Commit messages, diffs, and canonical project docs (`SPEC.md`, etc.) carry durable history; `.handoff/` stays focused on active work and can be wiped between milestones.
   - **External sync/deploy tools do not honor `.gitignore`:** if your repo uses `rsync` sync scripts, `tar`, or Docker builds (`.dockerignore`), exclude `.worktrees/` and `.handoff/` there too so active worktrees are not copied to remote hosts or build contexts.
8. **Shared gitignored project assets (absent from worktrees; no symlinks):**
   - Linked git worktrees only check out tracked files. *All* gitignored directories and files—`.venv/`, `.env`, local `data/`, third-party reference checkouts—exist only in `<main-root>` and are missing inside `.worktrees/<task-id>/`.
   - **Do not symlink gitignored dirs into worktrees:** empirically verified that a trailing-slash `.venv/` entry in `.gitignore` ignores directories, *not* symlinks, so a symlinked `.venv` shows up as untracked (`?? .venv`) and gets staged by `git add -A`. Document shared inputs under `BOARD.md`'s **Shared Assets** section and pass explicit `<main-root>/...` paths in commands and tests.

### 3. Explicit Non-Goals
- **No background daemon, server, or file watcher.**
- **No SQLite or external database** (works cleanly across sandboxes without WAL/locking headaches).
- **No network calls, telemetry, or vendor-specific API SDKs** (completely lab-agnostic).
- **No replacing git or inventing a bespoke branching model**—just standard branches + `git worktree` + clean merges to `main`.
- **No heavyweight multi-agent chat orchestration**—the human (or a coordinator session) assigns tasks; `agent-baton` makes execution and handoffs race-free.

### 4. Settled v0.1 / v0.2 Decisions

- **Implementation language & compatibility:** stdlib-only Python 3.9+ (`#!/usr/bin/env python3`, zero pip dependencies, `bin/baton` thin wrapper over sibling `agent_baton/` package, full `unittest` suite on real temporary git repos + worktrees).
- **Launch model (§0 verified):** Mode A (launch at `<main-root>`), with `git -C .worktrees/<id>` discipline, `PYTHONPATH=.` for worktree imports, and `<main-root>` cleanliness checks in `baton`; CLI commands remain cwd-agnostic via `--git-common-dir` so Mode B works too where sandboxes allow.
- **Worktree-always:** defer `--in-place` mode so `claim`, `pass`, `--resume`, and recovery keep one uniform mental model.
- **No `.venv` symlinks:** invoke `PYTHONPATH=. <main-root>/.venv/bin/python` directly.
- **CLI-only atomic locking:** `os.link` lock file, no raw `mkdir` shortcut, no `pid` field; `claimed_utc` carries into reports on `pass`/`release`/`recover` with automatic elapsed `duration`.
- **`BOARD.md` syntax:** Markdown pipe table in `.handoff/BOARD.md` (single source of truth, no companion `board.json`) with strict header-based parsing, fail-loud validation, cycle/dangling-dep detection, optional `Reads` column / `- **Reads:**` detail bullets for additive-only read-write warnings, live base-branch ref (`main`) + optional `@ <sha>` drift detection, and `baton check --board --json`.
- **Worker vs. coordinator output safety (`v0.2`):** Default `baton status` and `baton release` never print runnable `git merge`, `baton recover`, or `baton cleanup` commands (preventing workers from acting on them); coordinators pass `baton status --coordinator` for `[COORDINATOR ONLY]` action hints. `baton check <id>` fails on dirty/untracked worktrees by default (`--allow-dirty` for mid-flight checks).
- **Coordinator recovery UX:** `baton claim` has **no** `--steal` flag; dedicated coordinator-only `baton recover <id> --reason "..."` handles `PARTIAL` claims (with `<30s` live-claim guard unless `--force`) and abandoned `ACTIVE` locks (requires `--abandon`, non-destructive by default—preserves WIP and transitions to `status: passed` for `--resume`; `--reset --discard-wip` only on explicit opt-in). Recovery keeps the lock and checkout when worktree contents cannot be verified. Repair the checkout or save any work before explicitly discarding it.
- **Operator roster & headless spawn (`v0.2`):** Machine-local `~/.config/agent-baton/roster.json` (operator-owned, never read from target repos; supports optional `enabled` kill-switch and `strengths` tags alongside `notes`) + `baton roster [--init|--check|--json]` (offline binary/version/freshness check) + coordinator-only `baton spawn <id> --profile <name>` logging to `.handoff/logs/<id>.log` (pre-flight board checks, claim before launch, `shell=False`, `--dry-run`, `--background`). Paired with the optional machine-local [skills/baton-coordinator/SKILL.md](skills/baton-coordinator/SKILL.md) playbook (installable via `scripts/install.sh --with-skill`; stops after Wave 1 launch by default, with optional watch mode).
- **Merge helper scope:** Read-only on `main` (no `baton merge` subcommand); coordinator merges manually after reviewing `baton status --coordinator`. Use a fast-forward or `--no-ff` merge to preserve the released commit's ancestry. Squash and rebase merges can replace that commit and leave dependents blocked. Review any warning that the task branch moved after release before merging it.
- **Install & messy-repo ergonomics:** `scripts/install.sh` symlinks `bin/baton` to `~/.local/bin/baton` and `~/.local/bin/git-baton` (resolving templates via `Path(__file__).resolve()`). `baton init` preserves all existing content outside `<!-- baton:start --> ... <!-- baton:end -->`, never clobbers an existing `.handoff/BOARD.md`, uses neutral doc references, detects local gitignored assets, and warns on already-tracked `.handoff/`/`.worktrees/`, `.dockerignore`, or legacy `HANDOFF.md` files.

### 5. Live Dogfood Runs
- **First dogfood (`v0.1`):** Four parallel offline tasks on a private Python project split across Claude Opus 5.5 (High/Medium), Codex Astra 6.2 High, and a mid-flight Gemini 4 Neon High → Codex Sol 6.2 High handoff (**0 merge conflicts, 83/83 combined tests passing, clean `main`**). Each task owned a disjoint set of source modules plus its own per-feature test file (`tests/test_<feature>.py`).
- **Second dogfood (`v0.3.0` — `baton spawn`, `baton-coordinator`, `Depends On`, `baton recover`):** Two-wave offline milestone (5 tasks: Wave 1 `T1`–`T4` spawned in parallel via `baton spawn --background` across Claude Opus 5.5 Medium/High and Codex Astra/Sol 6.2 High; Wave 2 `T5` gated by `Depends On: T1, T2, T3, T4` until all 4 commits merged to `main`). Caught a real `agy` flag-ordering bug in `templates/roster.example.json` (`-p` before `--model` swallowed `--model`), exercised `baton recover T5 --abandon` → `baton spawn T5 --resume --profile astra-6.2-high`, and landed all 5 branches cleanly (**0 merge conflicts, 153/153 combined tests passing, clean `main`**).
