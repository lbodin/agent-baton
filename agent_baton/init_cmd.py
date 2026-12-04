"""Idempotent, non-destructive `baton init` with messy-repo safeguards."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Sequence, Tuple

from . import BatonError
from .git_ops import RepoPaths, default_base_ref, list_ignored_local_assets, tracked_files_under

START_MARKER = "<!-- baton:start -->"
END_MARKER = "<!-- baton:end -->"
GITIGNORE_HEADER = "# agent-baton (ephemeral coordination state)"
GITIGNORE_REQUIRED = (".handoff/", ".worktrees/")
LEGACY_HANDOFF_CANDIDATES = (
    "HANDOFF.md",
    "docs/HANDOFF.md",
    "handoff.md",
)


@dataclass
class InitResult:
    main_root: Path
    created: Tuple[str, ...]
    updated: Tuple[str, ...]
    unchanged: Tuple[str, ...]
    warnings: Tuple[str, ...]
    notes: Tuple[str, ...] = ()


def templates_dir() -> Path:
    """Resolve templates/ relative to the real package location (symlink-safe)."""
    return Path(__file__).resolve().parent.parent / "templates"


def extract_delimited_block(text: str, source_name: str) -> str:
    start = text.find(START_MARKER)
    end = text.find(END_MARKER)
    if start == -1 or end == -1 or end < start:
        raise BatonError(
            f"Template {source_name} is missing a valid {START_MARKER} ... {END_MARKER} block."
        )
    return text[start : end + len(END_MARKER)]


def upsert_delimited_file(target_path: Path, template_text: str) -> str:
    """Create or idempotently update only the delimited baton block in target_path.

    Returns one of: 'created', 'updated', 'unchanged'.
    """
    block = extract_delimited_block(template_text, target_path.name)

    if not target_path.exists():
        content = template_text if template_text.endswith("\n") else template_text + "\n"
        target_path.write_text(content, encoding="utf-8")
        return "created"

    existing = target_path.read_text(encoding="utf-8")
    start = existing.find(START_MARKER)
    end = existing.find(END_MARKER)

    if (start != -1) ^ (end != -1) or (start != -1 and end < start):
        raise BatonError(
            f"Refusing to modify {target_path}: found unmatched or out-of-order "
            f"{START_MARKER} / {END_MARKER} markers."
        )

    if target_path.name in ("CLAUDE.md", "GEMINI.md"):
        outside = existing if start == -1 else existing[:start] + existing[end + len(END_MARKER) :]
        if any(line.strip() in ("@AGENTS.md", "@./AGENTS.md") for line in outside.splitlines()):
            if start == -1:
                return "unchanged"
            block = ""

    if start != -1 and end != -1:
        new_content = existing[:start] + block + existing[end + len(END_MARKER) :]
    else:
        if existing and not existing.endswith("\n"):
            sep = "\n\n"
        elif existing and not existing.endswith("\n\n"):
            sep = "\n"
        else:
            sep = ""
        new_content = existing + sep + block + "\n"

    if new_content == existing:
        return "unchanged"

    target_path.write_text(new_content, encoding="utf-8")
    return "updated"


def ensure_gitignore_entries(gitignore_path: Path, entries: Sequence[str]) -> str:
    """Ensure required ignore entries exist in .gitignore under their own section header."""
    if not gitignore_path.exists():
        content = GITIGNORE_HEADER + "\n" + "\n".join(entries) + "\n"
        gitignore_path.write_text(content, encoding="utf-8")
        return "created"

    existing = gitignore_path.read_text(encoding="utf-8")
    existing_lines = {line.strip() for line in existing.splitlines()}
    missing = [e for e in entries if e not in existing_lines]
    if not missing:
        return "unchanged"

    if not existing.strip():
        new_content = GITIGNORE_HEADER + "\n" + "\n".join(missing) + "\n"
    else:
        prefix = existing.rstrip("\n")
        block = (
            "\n".join(missing)
            if GITIGNORE_HEADER in existing_lines
            else GITIGNORE_HEADER + "\n" + "\n".join(missing)
        )
        new_content = prefix + "\n\n" + block + "\n"
    gitignore_path.write_text(new_content, encoding="utf-8")
    return "updated"


def init_repo(repo: RepoPaths) -> InitResult:
    """Initialize agent-baton in a git repository idempotently and non-destructively."""
    tpl_dir = templates_dir()
    created: List[str] = []
    updated: List[str] = []
    unchanged: List[str] = []
    warnings: List[str] = []
    notes: List[str] = []

    for filename in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        target = repo.main_root / filename
        if target.is_symlink():
            try:
                includes_agents = filename != "AGENTS.md" and target.resolve() == repo.main_root / "AGENTS.md"
            except (OSError, RuntimeError):
                includes_agents = False
            if not includes_agents:
                warnings.append(f"Left symlinked {filename} untouched.")
            unchanged.append(filename)
            continue
        tpl_path = tpl_dir / filename
        if not tpl_path.exists():
            raise BatonError(f"Missing template file: {tpl_path}")
        status = upsert_delimited_file(
            target,
            tpl_path.read_text(encoding="utf-8"),
        )
        if status == "created":
            created.append(filename)
        elif status == "updated":
            updated.append(filename)
        else:
            unchanged.append(filename)

    gi_status = ensure_gitignore_entries(
        repo.main_root / ".gitignore",
        GITIGNORE_REQUIRED,
    )
    if gi_status == "created":
        created.append(".gitignore")
    elif gi_status == "updated":
        updated.append(".gitignore")
    else:
        unchanged.append(".gitignore")

    # Create gitignored operational directories.
    repo.locks_dir.mkdir(parents=True, exist_ok=True)
    repo.reports_dir.mkdir(parents=True, exist_ok=True)
    repo.worktrees_dir.mkdir(parents=True, exist_ok=True)

    # Never overwrite an existing .handoff/BOARD.md.
    if not repo.board_path.exists():
        board_tpl = tpl_dir / "BOARD.md"
        if not board_tpl.exists():
            raise BatonError(f"Missing template file: {board_tpl}")
        text = board_tpl.read_text(encoding="utf-8").replace(
            "`<base-branch>`", f"`{default_base_ref(repo)}`", 1
        )
        repo.board_path.write_text(
            text if text.endswith("\n") else text + "\n",
            encoding="utf-8",
        )
        created.append(".handoff/BOARD.md")
    else:
        unchanged.append(".handoff/BOARD.md")

    # Messy-repo check 1: already-tracked files under .handoff/ or .worktrees/.
    tracked = tracked_files_under(repo, [".handoff", ".worktrees"])
    if tracked:
        warnings.append(
            f"Found {len(tracked)} already-tracked file(s) under .handoff/ or .worktrees/ "
            "(gitignore does not untrack existing files). Run: "
            "git rm --cached -r .handoff .worktrees"
        )

    # Messy-repo check 2: legacy HANDOFF.md files left untouched.
    for candidate in LEGACY_HANDOFF_CANDIDATES:
        if (repo.main_root / candidate).exists():
            warnings.append(
                f"Detected existing '{candidate}' (left untouched). "
                "When .handoff/BOARD.md is present, baton treats it as the active board."
            )

    # Messy-repo check 3: .dockerignore missing .worktrees/ or .handoff/.
    dockerignore = repo.main_root / ".dockerignore"
    if dockerignore.exists():
        di_lines = {line.strip().rstrip("/") for line in dockerignore.read_text(encoding="utf-8").splitlines()}
        missing_di = [p for p in (".worktrees", ".handoff") if p not in di_lines]
        if missing_di:
            warnings.append(
                f"Existing .dockerignore does not exclude {', '.join(missing_di)} "
                "(Docker builds ignore .gitignore and would copy linked worktrees)."
            )

    # Practical operational reminders for worktree-based workflows.
    notes.append(
        ".worktrees/ and .handoff/ are only gitignored: exclude them from rsync/deploy "
        "scripts or external sync tools (which do not honor .gitignore)."
    )

    ignored_assets = list_ignored_local_assets(repo)
    if ignored_assets:
        preview = ", ".join(ignored_assets[:8])
        if len(ignored_assets) > 8:
            preview += f", ... (+{len(ignored_assets) - 8} more)"
        notes.append(
            f"Detected gitignored local assets absent from linked worktrees: {preview}. "
            "Document any needed by tests/acceptance commands under 'Shared Assets' in .handoff/BOARD.md "
            "using explicit <main-root>/... paths."
        )

    return InitResult(
        main_root=repo.main_root,
        created=tuple(created),
        updated=tuple(updated),
        unchanged=tuple(unchanged),
        warnings=tuple(warnings),
        notes=tuple(notes),
    )
