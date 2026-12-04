"""Strict parser and ownership/dependency validator for .handoff/BOARD.md."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import BoardError

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SEPARATOR_CELL_RE = re.compile(r"^:?-{3,}:?$")
UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)\|")
BASE_LINE_RE = re.compile(
    r"^\s*-\s*\*\*Base branch(?:\s*/\s*commit)?:\*\*\s*(.+)$",
    re.IGNORECASE,
)
NONE_TOKENS = {"", "-", "—", "–", "none", "n/a", "na"}
FORBIDDEN_TOP_SEGMENTS = {".git", ".handoff", ".worktrees"}
GLOB_CHARS = set("*?[")


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    summary: str
    owned_files: Tuple[str, ...]
    depends_on: Tuple[str, ...]
    acceptance_check: str
    line_number: int
    reads: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, object]:
        return {
            "id": self.task_id,
            "summary": self.summary,
            "owned_files": list(self.owned_files),
            "reads": list(self.reads),
            "depends_on": list(self.depends_on),
            "acceptance_check": self.acceptance_check,
            "line_number": self.line_number,
        }


@dataclass(frozen=True)
class Board:
    base_branch: str
    tasks: Tuple[TaskSpec, ...]
    tasks_by_id: Dict[str, TaskSpec]
    base_commit_hint: Optional[str] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "base_branch": self.base_branch,
            "base_commit_hint": self.base_commit_hint,
            "tasks": [t.to_dict() for t in self.tasks],
        }


def _strip_ticks(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and s.startswith("`") and s.endswith("`"):
        s = s[1:-1].strip()
    return s


def normalize_owned_path(raw: str, line_number: int) -> str:
    """Normalize and validate an owned file or directory path from BOARD.md."""
    cleaned = _strip_ticks(raw).replace("\\", "/").strip()
    if not cleaned:
        raise BoardError(f"BOARD.md line {line_number}: empty path in Owned Files.")
    if any(ch in GLOB_CHARS for ch in cleaned):
        raise BoardError(
            f"BOARD.md line {line_number}: glob pattern '{cleaned}' is not allowed; "
            "list explicit files or directory prefixes (e.g. 'pipeline/')."
        )
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:/", cleaned):
        raise BoardError(
            f"BOARD.md line {line_number}: owned path '{cleaned}' must be repo-relative."
        )

    raw_parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if not raw_parts:
        raise BoardError(
            f"BOARD.md line {line_number}: owned path '{cleaned}' cannot refer to repo root."
        )
    if any(p == ".." for p in raw_parts):
        raise BoardError(
            f"BOARD.md line {line_number}: owned path '{cleaned}' cannot contain '..'."
        )
    if raw_parts[0] in FORBIDDEN_TOP_SEGMENTS:
        raise BoardError(
            f"BOARD.md line {line_number}: owned path '{cleaned}' cannot target '{raw_parts[0]}/'."
        )

    return str(PurePosixPath(*raw_parts))


def normalize_repo_rel_path(raw: str) -> str:
    """Normalize a repo-relative path reported by git."""
    cleaned = raw.replace("\\", "/").strip()
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    return str(PurePosixPath(*parts)) if parts else ""


def paths_overlap(a: str, b: str) -> bool:
    """Return True if two normalized repo-relative paths match or contain one another."""
    return a == b or b.startswith(a + "/") or a.startswith(b + "/")


def path_within_owned(file_path: str, owned_files: Sequence[str]) -> bool:
    """Return True if file_path is equal to or inside any declared owned path."""
    norm = normalize_repo_rel_path(file_path)
    return any(norm == owned or norm.startswith(owned + "/") for owned in owned_files)


def _split_table_row(line: str) -> List[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith(r"\|"):
        stripped = stripped[:-1]
    cells = UNESCAPED_PIPE_RE.split(stripped)
    return [c.replace(r"\|", "|").strip() for c in cells]


def _is_separator_row(cells: Sequence[str]) -> bool:
    return bool(cells) and all(SEPARATOR_CELL_RE.match(c.replace(" ", "")) for c in cells)


def _parse_base_info(lines: Sequence[str]) -> Tuple[str, Optional[str]]:
    for line in lines:
        m = BASE_LINE_RE.match(line)
        if not m:
            continue
        rest = m.group(1).strip()
        quoted_branch = re.match(r"`([^`]+)`", rest)
        if quoted_branch:
            branch = quoted_branch[1].strip()
            remainder = rest[quoted_branch.end():].lstrip()
            commit_part = remainder[1:] if remainder.startswith("@") else ""
        else:
            branch_part, _, commit_part = rest.partition("@")
            branch = branch_part.split()[0].strip() if branch_part.split() else ""
        if not branch or branch.startswith("<"):
            branch = "main"

        commit_hint: Optional[str] = None
        if commit_part.strip():
            bt_commit = re.search(r"`([^`]+)`", commit_part)
            raw_hint = (
                bt_commit.group(1).strip()
                if bt_commit
                else (commit_part.split()[0].strip() if commit_part.split() else "")
            )
            if (
                raw_hint
                and not raw_hint.startswith("<")
                and raw_hint.upper() != "HEAD"
                and raw_hint.lower() not in NONE_TOKENS
            ):
                commit_hint = raw_hint
        return branch, commit_hint
    return "main", None


def _map_headers(headers: Sequence[str], line_number: int) -> Dict[str, int]:
    col_map: Dict[str, int] = {}
    for idx, raw_h in enumerate(headers):
        h = raw_h.strip().lower()
        if h in ("id", "task", "task id"):
            col_map["id"] = idx
        elif h in ("summary", "title", "description"):
            col_map["summary"] = idx
        elif h in ("exclusive owned files", "owned files", "owned paths", "files"):
            col_map["owned"] = idx
        elif h in (
            "read-only inputs",
            "read-only refs",
            "read-only files",
            "read-only deps",
            "read-only",
            "reads",
            "read only",
        ):
            col_map["reads"] = idx
        elif h in ("depends on", "dependencies", "deps"):
            col_map["depends_on"] = idx
        elif h in ("acceptance check", "acceptance", "check", "test"):
            col_map["acceptance"] = idx
    if "id" not in col_map or "owned" not in col_map:
        raise BoardError(
            f"BOARD.md line {line_number}: tasks table must include 'ID' and "
            "'Exclusive Owned Files' (or 'Owned Files') columns."
        )
    return col_map


def parse_board_text(text: str) -> Board:
    """Parse BOARD.md text into a validated Board structure (syntax-level)."""
    lines = text.splitlines()
    base_branch, base_commit_hint = _parse_base_info(lines)

    # Prefer the table under a '## Tasks' heading; fall back to first pipe table.
    search_start = 0
    for idx, line in enumerate(lines):
        if re.match(r"^##\s+Tasks\b", line.strip(), re.IGNORECASE):
            search_start = idx + 1
            break

    header_idx: Optional[int] = None
    for idx in range(search_start, len(lines) - 1):
        line = lines[idx].strip()
        if "|" not in line or not line.startswith("|"):
            continue
        next_line = lines[idx + 1].strip()
        if "|" in next_line and _is_separator_row(_split_table_row(next_line)):
            header_idx = idx
            break

    if header_idx is None:
        raise BoardError(
            "BOARD.md does not contain a valid Markdown tasks table under '## Tasks'."
        )

    headers = _split_table_row(lines[header_idx])
    sep_cells = _split_table_row(lines[header_idx + 1])
    if len(sep_cells) != len(headers):
        raise BoardError(
            f"BOARD.md line {header_idx + 2}: separator row has {len(sep_cells)} "
            f"columns, expected {len(headers)}."
        )

    col_map = _map_headers(headers, header_idx + 1)
    expected_cols = len(headers)

    tasks: List[TaskSpec] = []
    seen_ids: Dict[str, int] = {}

    row_idx = header_idx + 2
    while row_idx < len(lines):
        raw_line = lines[row_idx]
        stripped = raw_line.strip()
        if not stripped or not stripped.startswith("|"):
            break
        line_no = row_idx + 1
        cells = _split_table_row(raw_line)
        if len(cells) != expected_cols:
            raise BoardError(
                f"BOARD.md line {line_no}: expected {expected_cols} columns, "
                f"got {len(cells)} (escape literal '|' inside commands as '\\|')."
            )

        task_id = _strip_ticks(cells[col_map["id"]])
        if not TASK_ID_RE.fullmatch(task_id):
            raise BoardError(
                f"BOARD.md line {line_no}: invalid task ID '{task_id}' "
                "(allowed: alphanumeric start, then letters/digits/._-)."
            )
        if task_id in seen_ids:
            raise BoardError(
                f"BOARD.md line {line_no}: duplicate task ID '{task_id}' "
                f"(first defined on line {seen_ids[task_id]})."
            )
        seen_ids[task_id] = line_no

        raw_owned = cells[col_map["owned"]].strip()
        owned_items = [item for item in raw_owned.split(",") if item.strip()]
        if not owned_items:
            raise BoardError(
                f"BOARD.md line {line_no}: task '{task_id}' must declare at least one owned file."
            )
        owned_files = tuple(normalize_owned_path(item, line_no) for item in owned_items)

        reads: List[str] = []
        if "reads" in col_map:
            raw_reads = cells[col_map["reads"]].strip()
            if _strip_ticks(raw_reads).lower() not in NONE_TOKENS:
                for read_item in raw_reads.split(","):
                    if _strip_ticks(read_item).lower() in NONE_TOKENS:
                        continue
                    norm_read = normalize_owned_path(read_item, line_no)
                    if norm_read not in reads:
                        reads.append(norm_read)

        deps: List[str] = []
        if "depends_on" in col_map:
            raw_deps = cells[col_map["depends_on"]].strip()
            if _strip_ticks(raw_deps).lower() not in NONE_TOKENS:
                for dep_item in raw_deps.split(","):
                    dep = _strip_ticks(dep_item)
                    if dep.lower() in NONE_TOKENS:
                        continue
                    if not TASK_ID_RE.fullmatch(dep):
                        raise BoardError(
                            f"BOARD.md line {line_no}: invalid dependency ID '{dep}' on task '{task_id}'."
                        )
                    if dep not in deps:
                        deps.append(dep)

        summary = cells[col_map["summary"]].strip() if "summary" in col_map else ""
        acceptance = (
            _strip_ticks(cells[col_map["acceptance"]]) if "acceptance" in col_map else ""
        )

        tasks.append(
            TaskSpec(
                task_id=task_id,
                summary=summary,
                owned_files=owned_files,
                depends_on=tuple(deps),
                acceptance_check=acceptance,
                line_number=line_no,
                reads=tuple(reads),
            )
        )
        row_idx += 1

    if not tasks:
        raise BoardError("BOARD.md tasks table contains no task rows.")

    # Also parse optional per-task `- **Reads:** ...` bullets under `### <ID> ...` sections.
    detail_reads = _parse_detail_reads(lines, {t.task_id for t in tasks})
    if detail_reads:
        merged_tasks: List[TaskSpec] = []
        for task in tasks:
            extra = detail_reads.get(task.task_id)
            if extra:
                combined = list(task.reads)
                for path in extra:
                    if path not in combined:
                        combined.append(path)
                merged_tasks.append(
                    TaskSpec(
                        task_id=task.task_id,
                        summary=task.summary,
                        owned_files=task.owned_files,
                        depends_on=task.depends_on,
                        acceptance_check=task.acceptance_check,
                        line_number=task.line_number,
                        reads=tuple(combined),
                    )
                )
            else:
                merged_tasks.append(task)
        tasks = merged_tasks

    return Board(
        base_branch=base_branch,
        tasks=tuple(tasks),
        tasks_by_id={t.task_id: t for t in tasks},
        base_commit_hint=base_commit_hint,
    )


TASK_HEADING_RE = re.compile(r"^###\s+`?([A-Za-z0-9][A-Za-z0-9._-]*)`?(?:\s|$|—|-|:)")
DETAIL_READS_RE = re.compile(
    r"^\s*-\s*\*\*(?:Reads|Read-Only(?:\s+Inputs|\s+Refs|\s+Files|\s+Deps)?):\*\*\s*(.+)$",
    re.IGNORECASE,
)


def _parse_detail_reads(lines: Sequence[str], valid_task_ids: Set[str]) -> Dict[str, List[str]]:
    """Parse optional `- **Reads:** ...` bullets inside `### <task-id>` detail sections."""
    result: Dict[str, List[str]] = {}
    current_task: Optional[str] = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("## ") and not stripped.startswith("### "):
            current_task = None
            continue
        m_head = TASK_HEADING_RE.match(stripped)
        if m_head:
            tid = m_head.group(1)
            current_task = tid if tid in valid_task_ids else None
            continue
        if current_task is None:
            continue
        m_reads = DETAIL_READS_RE.match(line)
        if not m_reads:
            continue
        raw_val = m_reads.group(1).strip()
        if _strip_ticks(raw_val).lower() in NONE_TOKENS or re.fullmatch(
            r"\*\(optional(?:\s+[^)]*)?\)\*", raw_val, re.IGNORECASE
        ):
            continue
        line_no = idx + 1
        bucket = result.setdefault(current_task, [])
        for item in raw_val.split(","):
            if _strip_ticks(item).lower() in NONE_TOKENS:
                continue
            norm = normalize_owned_path(item, line_no)
            if norm not in bucket:
                bucket.append(norm)
    return result


def load_board(board_path: Path) -> Board:
    if not board_path.exists():
        raise BoardError(
            f"Board file not found at {board_path}. Run 'baton init' and populate .handoff/BOARD.md."
        )
    return parse_board_text(board_path.read_text(encoding="utf-8"))


def find_dependency_errors(board: Board) -> List[str]:
    """Validate unknown dependencies, self-dependencies, and dependency cycles."""
    errors: List[str] = []
    for task in board.tasks:
        for dep in task.depends_on:
            if dep == task.task_id:
                errors.append(f"Task '{task.task_id}' cannot depend on itself.")
            elif dep not in board.tasks_by_id:
                errors.append(
                    f"Task '{task.task_id}' (line {task.line_number}) depends on unknown task '{dep}'."
                )

    # 3-color DFS for cycle detection (only over known task IDs).
    color: Dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: List[str] = []
    reported_cycles: Set[Tuple[str, ...]] = set()

    def dfs(tid: str) -> None:
        color[tid] = 1
        stack.append(tid)
        for dep in board.tasks_by_id[tid].depends_on:
            if dep not in board.tasks_by_id or dep == tid:
                continue
            state = color.get(dep, 0)
            if state == 1:
                cycle = tuple(stack[stack.index(dep) :] + [dep])
                if cycle not in reported_cycles:
                    reported_cycles.add(cycle)
                    errors.append(f"Dependency cycle detected: {' -> '.join(cycle)}")
            elif state == 0:
                dfs(dep)
        stack.pop()
        color[tid] = 2

    for task in board.tasks:
        if color.get(task.task_id, 0) == 0:
            dfs(task.task_id)

    return errors


def transitive_dependencies(board: Board) -> Dict[str, Set[str]]:
    """Return map of task_id -> all direct and transitive predecessor task IDs."""
    memo: Dict[str, Set[str]] = {}

    def resolve(tid: str, visiting: Set[str]) -> Set[str]:
        if tid in memo:
            return memo[tid]
        ancestors: Set[str] = set()
        visiting.add(tid)
        for dep in board.tasks_by_id[tid].depends_on:
            if dep in board.tasks_by_id and dep not in visiting:
                ancestors.add(dep)
                ancestors.update(resolve(dep, visiting))
        visiting.remove(tid)
        memo[tid] = ancestors
        return ancestors

    for task in board.tasks:
        resolve(task.task_id, set())
    return memo


def find_ownership_overlaps(board: Board) -> List[str]:
    """Find overlapping owned paths across any pair of concurrently eligible tasks."""
    ancestors = transitive_dependencies(board)
    errors: List[str] = []
    tasks = board.tasks
    for i in range(len(tasks)):
        a = tasks[i]
        for j in range(i + 1, len(tasks)):
            b = tasks[j]
            # Serialized tasks (one transitively depends on the other) cannot run concurrently.
            if a.task_id in ancestors.get(b.task_id, set()) or b.task_id in ancestors.get(a.task_id, set()):
                continue
            for pa in a.owned_files:
                for pb in b.owned_files:
                    if paths_overlap(pa, pb):
                        errors.append(
                            f"Ownership overlap between concurrent tasks '{a.task_id}' ('{pa}') "
                            f"and '{b.task_id}' ('{pb}')."
                        )
    return errors


def find_read_write_warnings(board: Board) -> List[str]:
    """Warn when a task's declared Read-Only Inputs overlap a concurrent task's Owned Files."""
    ancestors = transitive_dependencies(board)
    warnings: List[str] = []
    for reader in board.tasks:
        if not reader.reads:
            continue
        for writer in board.tasks:
            if writer.task_id == reader.task_id:
                continue
            # Serialized tasks (via Depends On) are ordered cleanly.
            if (
                writer.task_id in ancestors.get(reader.task_id, set())
                or reader.task_id in ancestors.get(writer.task_id, set())
            ):
                continue
            for pr in reader.reads:
                for pw in writer.owned_files:
                    if paths_overlap(pr, pw):
                        warnings.append(
                            f"Read-write overlap (additive-only check): concurrent task '{reader.task_id}' "
                            f"reads '{pr}' which '{writer.task_id}' modifies ('{pw}'). Additive-only "
                            f"edits are safe in parallel; if breaking/interface changes are expected, "
                            f"add Depends On: {writer.task_id}."
                        )
    return warnings


def validate_board(board: Board) -> List[str]:
    """Return all dependency and ownership validation errors for a board."""
    errors = find_dependency_errors(board)
    errors.extend(find_ownership_overlaps(board))
    return errors
