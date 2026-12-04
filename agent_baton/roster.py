"""Machine-local operator roster (~/.config/agent-baton/roster.json) and `baton spawn`."""

from __future__ import annotations

import grp
import json
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import RosterError, StateError
from .board import TaskSpec, load_board
from .git_ops import RepoPaths, branch_for, ensure_has_commits, resolve_ref
from .init_cmd import templates_dir
from .state import (
    _check_claim_ownership,
    _require_task,
    check_dependencies_satisfied,
    claim_task,
    inspect_task_state,
    parse_utc_iso,
    read_report,
    rollback_spawn_claim,
    utc_now_iso,
)

VALID_PROMPT_MODES = ("arg", "stdin", "placeholder")
VALID_CWD_MODES = ("main", "worktree")
DEFAULT_STALE_DAYS = 30
_TOKEN_RE = re.compile(r"\{(model|effort|main_root|worktree|task_id|branch|prompt)\}")
_ENV_VAR_RE = re.compile(r"\$\{([^}]+)\}|\$([a-zA-Z_][a-zA-Z0-9_]*)")


def _account_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def default_roster_path() -> Path:
    """Use the account's home directory for executable profiles."""
    return _account_home() / ".config" / "agent-baton" / "roster.json"


def _is_private_group(gid: int) -> bool:
    if gid != os.getgid():
        return False
    uid = os.getuid()
    try:
        account = pwd.getpwuid(uid)
        group = grp.getgrgid(gid)
    except KeyError:
        return False
    # The group entry lists explicit members, but omits some primary members.
    return all(name == account.pw_name for name in group.gr_mem) and all(
        user.pw_uid == uid for user in pwd.getpwall() if user.pw_gid == gid
    )


def operator_roster_path(repo_root: Optional[Path] = None) -> Path:
    """Validate the account-local roster path before creating or using profiles."""
    path = default_roster_path()
    config = path.parent.parent
    uid = os.getuid()
    try:
        config_info = config.lstat()
    except FileNotFoundError:
        config_info = None

    if config_info is not None and stat.S_ISLNK(config_info.st_mode):
        if config_info.st_uid != uid:
            raise RosterError(f"Operator config symlink must be owned by your account: {config}")
        try:
            config = config.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise RosterError(f"Cannot resolve operator config symlink: {path.parent.parent}") from exc
        config_info = config.stat()
        path = config / path.parent.name / path.name

        # A writable ancestor could let another account replace the resolved directory.
        for parent in config.parents:
            info = parent.stat()
            if info.st_uid == 0 and info.st_mode & stat.S_ISVTX:
                continue  # A sticky system directory such as /tmp protects owned entries.
            if info.st_uid not in (0, uid) or info.st_mode & 0o002 or (
                info.st_mode & 0o020 and not _is_private_group(info.st_gid)
            ):
                raise RosterError(f"Operator config symlink has an untrusted parent: {parent}")

    if config_info is not None and (
        not stat.S_ISDIR(config_info.st_mode)
        or config_info.st_uid != uid
        or config_info.st_mode & 0o002
        or (config_info.st_mode & 0o020 and not _is_private_group(config_info.st_gid))
    ):
        raise RosterError(f"Operator config directory must be owned by your account and private to write: {config}")

    for candidate in (path.parent, path):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        expected_type = stat.S_ISREG if candidate == path else stat.S_ISDIR
        if not expected_type(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
            raise RosterError(f"Operator roster path must be owned by your account and private to write: {candidate}")
    if repo_root is not None and path.resolve().is_relative_to(repo_root.resolve()):
        raise RosterError("The operator roster must be outside the target repository.")
    return path


@dataclass(frozen=True)
class ProfileSpec:
    name: str
    lab: str
    agent: str
    binary: str
    model: str
    effort: str
    headless_args: Tuple[str, ...]
    prompt_mode: str = "arg"
    cwd_mode: str = "main"
    env: Tuple[Tuple[str, str], ...] = ()
    verified_utc: Optional[str] = None
    stale_after_days: int = DEFAULT_STALE_DAYS
    notes: str = ""
    version_args: Tuple[str, ...] = ("--version",)
    enabled: bool = True
    strengths: Tuple[str, ...] = ()

    def env_dict(self) -> Dict[str, str]:
        return dict(self.env)

    def to_dict(self) -> Dict[str, object]:
        return {
            "name": self.name,
            "enabled": self.enabled,
            "lab": self.lab,
            "agent": self.agent,
            "binary": self.binary,
            "model": self.model,
            "effort": self.effort,
            "strengths": list(self.strengths),
            "headless_args": list(self.headless_args),
            "prompt_mode": self.prompt_mode,
            "cwd_mode": self.cwd_mode,
            "env": dict(self.env),
            "verified_utc": self.verified_utc,
            "stale_after_days": self.stale_after_days,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class Roster:
    path: Path
    version: int
    profiles: Tuple[ProfileSpec, ...]
    profiles_by_name: Dict[str, ProfileSpec]


@dataclass(frozen=True)
class ProfileCheckResult:
    name: str
    ok: bool
    resolved_binary: Optional[str]
    version_output: Optional[str]
    verified_utc: Optional[str]
    age_days: Optional[int]
    errors: Tuple[str, ...]
    warnings: Tuple[str, ...]
    enabled: bool = True

    def to_dict(self) -> Dict[str, object]:
        return {
            "name": self.name,
            "enabled": self.enabled,
            "ok": self.ok,
            "resolved_binary": self.resolved_binary,
            "version_output": self.version_output,
            "verified_utc": self.verified_utc,
            "age_days": self.age_days,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class SpawnPlan:
    repo: RepoPaths
    task_id: str
    profile: ProfileSpec
    argv: Tuple[str, ...]
    cwd: Path
    log_path: Path
    prompt: str
    stdin_payload: Optional[str]
    env_overrides: Tuple[Tuple[str, str], ...]
    resume: bool
    base_ref: str

    def to_dict(self) -> Dict[str, object]:
        return {
            "task_id": self.task_id,
            "profile": self.profile.name,
            "argv": list(self.argv),
            "cwd": str(self.cwd),
            "log_path": str(self.log_path),
            "resume": self.resume,
            "base_ref": self.base_ref,
            "prompt_mode": self.profile.prompt_mode,
            "env_overrides": dict(self.env_overrides),
        }


def init_roster(path: Optional[Path] = None, force: bool = False) -> Tuple[Path, bool]:
    """Create starter roster.json from templates/roster.example.json (non-destructive)."""
    target = (path or operator_roster_path()).expanduser()
    if target.exists() and not force:
        return target, False
    tpl = templates_dir() / "roster.example.json"
    if not tpl.exists():
        raise RosterError(f"Missing starter template: {tpl}")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = tpl.read_text(encoding="utf-8")
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(text if text.endswith("\n") else text + "\n")
        if force:
            temporary.replace(target)
        else:
            try:
                os.link(temporary, target)
            except FileExistsError:
                return target, False
    finally:
        temporary.unlink(missing_ok=True)
    return target, True


def _parse_profile(name: str, raw: object) -> ProfileSpec:
    if not isinstance(raw, dict):
        raise RosterError(f"Profile '{name}' must be a JSON object.")

    binary = raw.get("binary")
    model = raw.get("model")
    headless_args = raw.get("headless_args")

    if not isinstance(binary, str) or not binary.strip():
        raise RosterError(f"Profile '{name}' is missing a non-empty string 'binary'.")
    if not isinstance(model, str) or not model.strip():
        raise RosterError(f"Profile '{name}' is missing a non-empty string 'model'.")
    if not isinstance(headless_args, list) or not all(isinstance(a, str) for a in headless_args):
        raise RosterError(f"Profile '{name}' must define 'headless_args' as a list of strings.")

    prompt_mode = str(raw.get("prompt_mode", "arg")).strip()
    if prompt_mode not in VALID_PROMPT_MODES:
        raise RosterError(
            f"Profile '{name}' has invalid prompt_mode '{prompt_mode}' "
            f"(allowed: {', '.join(VALID_PROMPT_MODES)})."
        )
    if prompt_mode == "placeholder" and not any("{prompt}" in a for a in headless_args):
        raise RosterError(
            f"Profile '{name}' uses prompt_mode='placeholder' but no element of headless_args contains '{{prompt}}'."
        )

    cwd_mode = str(raw.get("cwd_mode", "main")).strip()
    if cwd_mode not in VALID_CWD_MODES:
        raise RosterError(
            f"Profile '{name}' has invalid cwd_mode '{cwd_mode}' "
            f"(allowed: {', '.join(VALID_CWD_MODES)})."
        )

    # Old starter rosters duplicated this field in headless_args. Accept those
    # and empty lists while requiring a migration for previously ignored flags.
    legacy_flags = raw.get("sandbox_flags", [])
    if not isinstance(legacy_flags, list) or not all(isinstance(flag, str) for flag in legacy_flags):
        raise RosterError(f"Profile '{name}' must put sandbox flags in 'headless_args'.")
    if legacy_flags and not any(
        headless_args[i : i + len(legacy_flags)] == legacy_flags for i in range(len(headless_args))
    ):
        raise RosterError(f"Profile '{name}' must move 'sandbox_flags' into 'headless_args' in CLI order.")

    version_raw = raw.get("version_args", ["--version"])
    if not isinstance(version_raw, list) or not all(isinstance(s, str) for s in version_raw):
        raise RosterError(f"Profile '{name}' field 'version_args' must be a list of strings.")

    env_raw = raw.get("env", {})
    if not isinstance(env_raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env_raw.items()
    ):
        raise RosterError(f"Profile '{name}' field 'env' must be an object mapping strings to strings.")

    stale_days = raw.get("stale_after_days", DEFAULT_STALE_DAYS)
    if not isinstance(stale_days, int) or isinstance(stale_days, bool) or stale_days <= 0:
        raise RosterError(f"Profile '{name}' field 'stale_after_days' must be a positive integer.")

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise RosterError(f"Profile '{name}' field 'enabled' must be a boolean.")

    strengths_raw = raw.get("strengths", [])
    if not isinstance(strengths_raw, list) or not all(isinstance(s, str) for s in strengths_raw):
        raise RosterError(f"Profile '{name}' field 'strengths' must be a list of strings.")
    strengths = tuple(s.strip() for s in strengths_raw if s.strip())

    lab = str(raw.get("lab", "unknown")).strip() or "unknown"
    agent = str(raw.get("agent", lab)).strip() or lab
    effort = str(raw.get("effort", "")).strip()
    verified_raw = raw.get("verified_utc")
    verified_utc = str(verified_raw).strip() if isinstance(verified_raw, str) and verified_raw.strip() else None
    notes = str(raw.get("notes", "")).strip()

    return ProfileSpec(
        name=name,
        lab=lab,
        agent=agent,
        binary=binary.strip(),
        model=model.strip(),
        effort=effort,
        headless_args=tuple(headless_args),
        prompt_mode=prompt_mode,
        cwd_mode=cwd_mode,
        env=tuple(env_raw.items()),
        verified_utc=verified_utc,
        stale_after_days=stale_days,
        notes=notes,
        version_args=tuple(version_raw),
        enabled=enabled,
        strengths=strengths,
    )


def load_roster(path: Optional[Path] = None) -> Roster:
    target = (path or default_roster_path()).expanduser()
    if not target.is_file():
        raise RosterError(
            f"Roster file not found at {target}. "
            "Create one with 'baton roster --init' and edit it for your installed CLIs."
        )
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RosterError(f"Failed to parse roster file {target}: {exc}") from exc

    if not isinstance(raw, dict):
        raise RosterError(f"Roster file {target} must contain a top-level JSON object.")

    version = raw.get("version", 1)
    if version != 1:
        raise RosterError(f"Unsupported roster version '{version}' in {target} (expected 1).")

    raw_profiles = raw.get("profiles")
    if not isinstance(raw_profiles, dict) or not raw_profiles:
        raise RosterError(f"Roster file {target} must define a non-empty 'profiles' object.")

    profiles = tuple(_parse_profile(name, cfg) for name, cfg in raw_profiles.items())
    return Roster(
        path=target,
        version=version,
        profiles=profiles,
        profiles_by_name={p.name: p for p in profiles},
    )


def _merged_env(profile: ProfileSpec) -> Dict[str, str]:
    env = os.environ.copy()
    for key, val in profile.env:
        expanded = _ENV_VAR_RE.sub(lambda match: env.get(match[1] or match[2], match[0]), val)
        if key == "PATH":
            env[key] = os.pathsep.join(os.path.expanduser(part) for part in expanded.split(os.pathsep))
        else:
            env[key] = os.path.expanduser(expanded)
    return env


def resolve_binary(profile: ProfileSpec) -> Optional[str]:
    if profile.binary.startswith("~/"):
        raw_bin = str(_account_home() / profile.binary[2:])
    else:
        raw_bin = os.path.expanduser(profile.binary)
    if os.path.sep in raw_bin:
        p = Path(raw_bin)
        if p.is_absolute() and p.is_file() and os.access(str(p), os.X_OK):
            return str(p)
        return None
    env = _merged_env(profile)
    search_path = os.pathsep.join(
        path for path in env.get("PATH", os.defpath).split(os.pathsep) if os.path.isabs(path)
    )
    return shutil.which(raw_bin, path=search_path)


def check_roster(roster: Roster, timeout_seconds: float = 5.0) -> List[ProfileCheckResult]:
    """Offline local health check for every profile in roster.json (no network calls)."""
    results: List[ProfileCheckResult] = []
    now = datetime.now(timezone.utc)

    for profile in roster.profiles:
        if not profile.enabled:
            results.append(
                ProfileCheckResult(
                    name=profile.name,
                    ok=True,
                    resolved_binary=None,
                    version_output=None,
                    verified_utc=profile.verified_utc,
                    age_days=None,
                    errors=(),
                    warnings=("disabled in roster.json (enabled: false)",),
                    enabled=False,
                )
            )
            continue

        errors: List[str] = []
        warnings: List[str] = []
        resolved = resolve_binary(profile)
        version_out: Optional[str] = None

        if resolved is None:
            errors.append(f"binary not found or not executable: {profile.binary}")
        elif profile.version_args:
            try:
                proc = subprocess.run(
                    [resolved, *profile.version_args],
                    cwd=roster.path.resolve().parent,
                    env=_merged_env(profile),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                )
                combined = (proc.stdout or proc.stderr or "").strip()
                first_line = combined.splitlines()[0].strip() if combined else ""
                if proc.returncode != 0:
                    warnings.append(
                        f"version probe exited {proc.returncode}: {first_line or '(no output)'}"
                    )
                else:
                    version_out = first_line or "(ok)"
            except subprocess.TimeoutExpired:
                warnings.append(f"version probe timed out after {timeout_seconds:.0f}s")
            except OSError as exc:
                errors.append(f"failed to execute binary '{resolved}': {exc}")

        age_days: Optional[int] = None
        if not profile.verified_utc:
            warnings.append("missing 'verified_utc' timestamp; verify CLI flags and model ID locally")
        else:
            dt = parse_utc_iso(profile.verified_utc)
            if dt is None:
                # Also accept YYYY-MM-DD dates cleanly.
                try:
                    dt = datetime.strptime(profile.verified_utc, "%Y-%m-%d").replace(
                        tzinfo=timezone.utc
                    )
                except ValueError:
                    dt = None
            if dt is None:
                warnings.append(f"unparseable verified_utc '{profile.verified_utc}'")
            else:
                age_days = max(0, int((now - dt).total_seconds() // 86400))
                if age_days > profile.stale_after_days:
                    warnings.append(
                        f"verified_utc is {age_days} days old (> {profile.stale_after_days}d); "
                        "re-verify CLI flags and model catalog"
                    )

        results.append(
            ProfileCheckResult(
                name=profile.name,
                ok=not errors,
                resolved_binary=resolved,
                version_output=version_out,
                verified_utc=profile.verified_utc,
                age_days=age_days,
                errors=tuple(errors),
                warnings=tuple(warnings),
            )
        )
    return results


def _render_arg(template: str, variables: Dict[str, str]) -> str:
    return _TOKEN_RE.sub(lambda m: variables[m.group(1)], template)


def build_default_worker_prompt(
    repo: RepoPaths,
    task: TaskSpec,
    extra_prompt: Optional[str] = None,
    resume: bool = False,
) -> str:
    worktree = shlex.quote(str(repo.worktree_for(task.task_id)))
    instructions = shlex.quote(str(repo.main_root / "AGENTS.md"))
    board = shlex.quote(str(repo.board_path))
    python = repo.main_root / ".venv" / "bin" / "python"
    git_and_assets = (
        f"4. Use `git -C {worktree} ...` for git commands. For gitignored shared assets listed in "
        f"`BOARD.md`, use paths under `{shlex.quote(str(repo.main_root))}`."
    )
    if python.exists():
        git_and_assets += f" Use `PYTHONPATH=.` when invoking `{shlex.quote(str(python))}` inside `{worktree}`."

    if resume:
        report = shlex.quote(str(repo.report_for(task.task_id)))
        lines = [
            f"You are resuming a passed task `{task.task_id}`.",
            f"Read `{report}` first for prior handoff notes and context.",
            f"Before editing, inspect existing commits and any uncommitted WIP on `agent/{task.task_id}` "
            f"in `{worktree}`.",
        ]
    else:
        lines = [f"Execute task `{task.task_id}` from `.handoff/BOARD.md` following `AGENTS.md`."]
    lines.extend([
        "",
        f"1. Read `{instructions}` and `{board}` (especially `### {task.task_id}` and Shared Assets).",
        f"2. The coordinator has already claimed this task for you. Confirm it with `baton status`.",
        f"3. Work strictly inside `{worktree}` on branch `agent/{task.task_id}`. "
        f"Modify ONLY declared owned files: {', '.join(f'`{p}`' for p in task.owned_files)}.",
        git_and_assets,
        f"5. Commit all changes on `agent/{task.task_id}`, run `baton check {task.task_id}` and the acceptance tests, "
        f"then finish with `baton release {task.task_id} --note \"...\"` (or `baton pass {task.task_id} --note \"...\"` if handing off mid-flight).",
        "6. Leave merges, pushes, `baton recover`, `baton cleanup`, and `baton spawn` to the coordinator.",
    ])
    if extra_prompt and extra_prompt.strip():
        lines.extend(["", "Additional coordinator instructions:", extra_prompt.strip()])
    return "\n".join(lines)


def build_spawn_plan(
    repo: RepoPaths,
    task_id: str,
    profile: ProfileSpec,
    resume: bool = False,
    base_ref: Optional[str] = None,
    extra_prompt: Optional[str] = None,
) -> SpawnPlan:
    """Validate task eligibility and build a safe argv/log plan for spawning a worker."""
    ensure_has_commits(repo)
    board = load_board(repo.board_path)
    task = _require_task(board, task_id)
    report = read_report(repo, task_id) if resume else None
    effective_base = base_ref or (report.meta.get("base_ref") if report else "") or board.base_branch
    resolve_ref(repo, effective_base)

    # Pre-flight task eligibility so we don't burn tokens spawning a blocked/locked worker.
    _check_claim_ownership(repo, board, task, effective_base)
    rt = inspect_task_state(repo, task_id, effective_base, task)
    if rt.state in ("ACTIVE", "PARTIAL"):
        raise StateError(
            f"Cannot spawn '{task_id}': task is currently {rt.state}."
        )
    if rt.state in ("DONE_UNMERGED", "DONE_MERGED"):
        raise StateError(f"Cannot spawn '{task_id}': task is already {rt.state}.")
    if rt.state == "PASSED" and not resume:
        raise StateError(
            f"Task '{task_id}' is in status: passed; pass --resume to spawn a resuming worker."
        )
    if resume and rt.state != "PASSED":
        raise StateError(f"Cannot spawn with --resume: task '{task_id}' is {rt.state}, not PASSED.")
    if resume and (not rt.branch_exists or rt.worktree_status_error):
        raise StateError(f"Cannot resume '{task_id}': repair its branch or worktree before spawning.")
    if not resume and (rt.worktree_exists or rt.worktree_registered or rt.branch_exists):
        raise StateError(f"Cannot spawn '{task_id}': a stale branch or worktree already exists.")

    blocked = check_dependencies_satisfied(repo, task, effective_base)
    if blocked:
        raise StateError(
            f"Cannot spawn '{task_id}' due to unmet Depends On:\n- " + "\n- ".join(blocked)
        )

    if not profile.enabled:
        raise RosterError(
            f"Profile '{profile.name}' is disabled in roster.json (enabled: false). "
            "Enable it or choose another profile."
        )

    resolved_bin = resolve_binary(profile)
    if resolved_bin is None:
        raise RosterError(
            f"Profile '{profile.name}' binary is not found or not executable: {profile.binary}"
        )
    if Path(resolved_bin).resolve().is_relative_to(repo.main_root):
        raise RosterError(f"Profile '{profile.name}' must use a binary installed outside the target repo.")

    prompt = build_default_worker_prompt(
        repo,
        task,
        extra_prompt=extra_prompt,
        resume=resume,
    )
    wt_path = repo.worktree_for(task_id)
    variables = {
        "model": profile.model,
        "effort": profile.effort,
        "main_root": str(repo.main_root),
        "worktree": str(wt_path),
        "task_id": task_id,
        "branch": branch_for(task_id),
        "prompt": prompt,
    }

    rendered_args = [_render_arg(arg, variables) for arg in profile.headless_args]
    stdin_payload: Optional[str] = None
    if profile.prompt_mode == "arg":
        rendered_args.append(prompt)
    elif profile.prompt_mode == "stdin":
        stdin_payload = prompt

    cwd = wt_path if profile.cwd_mode == "worktree" else repo.main_root

    return SpawnPlan(
        repo=repo,
        task_id=task_id,
        profile=profile,
        argv=(resolved_bin, *rendered_args),
        cwd=cwd,
        log_path=repo.log_for(task_id),
        prompt=prompt,
        stdin_payload=stdin_payload,
        env_overrides=profile.env,
        resume=resume,
        base_ref=effective_base,
    )


def execute_spawn(plan: SpawnPlan, background: bool = False) -> Tuple[int, Optional[int]]:
    """Claim the task before starting its headless worker, and record the worker's output."""
    log_path = plan.repo.log_for(plan.task_id)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = _merged_env(plan.profile)
    env["BATON_WORKER"] = plan.task_id
    payload = plan.stdin_payload.encode("utf-8") if plan.stdin_payload is not None else None
    claim = claim_task(
        plan.repo,
        plan.task_id,
        agent=plan.profile.agent,
        model=plan.profile.model,
        resume=plan.resume,
        base_ref=plan.base_ref,
    )

    banner = (
        f"=== baton spawn {plan.task_id} ===\n"
        f"started_utc: {utc_now_iso()}\n"
        f"profile:     {plan.profile.name} ({plan.profile.agent}/{plan.profile.model})\n"
        f"cwd:         {plan.cwd}\n"
        f"argv:        {json.dumps(list(plan.argv))}\n"
        f"==============================\n\n"
    )

    def open_log(path: str, flags: int) -> int:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)

    try:
        with open(log_path, "a", encoding="utf-8", opener=open_log) as log:
            if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
                raise OSError(f"Expected a regular file for the worker log: {log_path}")
            log.write(banner)
            log.flush()
            options = dict(cwd=plan.cwd, env=env, stdout=log, stderr=subprocess.STDOUT)
            if background and payload is not None:
                # A detached child can read this at its own pace without blocking spawn.
                with tempfile.TemporaryFile() as prompt_file:
                    prompt_file.write(payload)
                    prompt_file.seek(0)
                    proc = subprocess.Popen(
                        plan.argv, stdin=prompt_file, start_new_session=True, **options
                    )
            else:
                proc = subprocess.Popen(
                    plan.argv,
                    stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
                    start_new_session=background,
                    **options,
                )
    except (OSError, ValueError) as exc:
        rollback_spawn_claim(plan.repo, claim)
        raise RosterError(f"Could not launch worker for '{plan.task_id}': {exc}") from exc

    if background:
        return proc.pid, None
    # communicate handles an early stdin close and reaps an exiting child.
    proc.communicate(input=payload)
    return proc.pid, proc.returncode
