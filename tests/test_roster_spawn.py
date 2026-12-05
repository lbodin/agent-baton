"""Tests for machine-local roster.json, `baton roster`, and `baton spawn`."""

from __future__ import annotations

import json
import os
import pwd
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Optional, Sequence
from unittest.mock import patch

from agent_baton import RosterError, StateError
from agent_baton.git_ops import discover_repo
from agent_baton.init_cmd import init_repo
from agent_baton.roster import (
    build_spawn_plan,
    check_roster,
    default_roster_path,
    execute_spawn,
    init_roster,
    load_roster,
    operator_roster_path,
)
from agent_baton.state import claim_task, inspect_task_state, pass_task, read_lock
from tests.helpers import BIN_BATON, REPO_ROOT, create_temp_git_repo, make_board_md, run_git


class TestRosterAndSpawn(unittest.TestCase):
    def _write_fake_worker_cli(self, directory: Path) -> Path:
        script = directory / "fake-agent-cli"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('fake-agent 1.2.3')\n"
            "    raise SystemExit(0)\n"
            "print('ARGV=' + json.dumps(sys.argv[1:]))\n"
            "print('CWD=' + os.getcwd())\n"
            "if not sys.stdin.isatty():\n"
            "    data = sys.stdin.read()\n"
            "    if data:\n"
            "        print('STDIN=' + data.strip().splitlines()[0])\n",
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    def _operator_roster(self, directory: Path) -> Path:
        path = directory.resolve() / ".config" / "agent-baton" / "roster.json"
        path.parent.parent.mkdir(mode=0o700)
        path.parent.mkdir(mode=0o700)
        return path

    def _run_baton(
        self,
        args: Sequence[str],
        cwd: Path,
        roster: Optional[Path] = None,
        env: Optional[dict] = None,
    ) -> subprocess.CompletedProcess:
        if roster is None:
            command = [sys.executable, str(BIN_BATON), *args]
        else:
            # Inject a temporary operator home through Python, never via a CLI option.
            harness = (
                "import sys; from pathlib import Path; "
                "sys.path.insert(0, sys.argv[1]); "
                "from agent_baton import roster, cli; "
                "roster.default_roster_path = lambda: Path(operator_roster); "
                "operator_roster = sys.argv[2]; sys.exit(cli.main(sys.argv[3:]))"
            )
            command = [sys.executable, "-c", harness, str(REPO_ROOT), str(roster), *args]
        return subprocess.run(
            command,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    def test_roster_init_and_check_offline(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="baton-roster-")
        self.addCleanup(tmp.cleanup)
        tmp_dir = Path(tmp.name)

        # --init creates starter roster non-destructively.
        roster_path = self._operator_roster(tmp_dir)
        target, created = init_roster(roster_path)
        self.assertTrue(created)
        self.assertEqual(target, roster_path)
        self.assertTrue(all(profile.verified_utc is None for profile in load_roster(roster_path).profiles))
        _, created_again = init_roster(roster_path)
        self.assertFalse(created_again)

        # Build a custom roster with one healthy executable, one stale verified_utc, and one missing binary.
        fake_bin = self._write_fake_worker_cli(tmp_dir)
        custom = {
            "version": 1,
            "profiles": {
                "good-profile": {
                    "lab": "claude",
                    "agent": "claude",
                    "binary": str(fake_bin),
                    "model": "opus-5.5",
                    "effort": "high",
                    "headless_args": ["-p", "--model", "{model}", "--effort", "{effort}"],
                    "verified_utc": "2026-12-01T00:00:00Z",
                },
                "stale-profile": {
                    "lab": "codex",
                    "agent": "codex",
                    "binary": str(fake_bin),
                    "model": "gpt-6.2-sol",
                    "effort": "high",
                    "headless_args": ["exec", "-m", "{model}"],
                    "verified_utc": "2020-01-01T00:00:00Z",
                },
                "missing-profile": {
                    "lab": "antigravity",
                    "agent": "gemini",
                    "binary": str(tmp_dir / "does-not-exist"),
                    "model": "gemini-4-neon",
                    "headless_args": ["-p"],
                },
            },
        }
        roster_path.write_text(json.dumps(custom, indent=2), encoding="utf-8")

        roster = load_roster(roster_path)
        results = {r.name: r for r in check_roster(roster)}
        self.assertTrue(results["good-profile"].ok)
        self.assertEqual(results["good-profile"].version_output, "fake-agent 1.2.3")
        self.assertEqual(results["good-profile"].warnings, ())

        self.assertTrue(results["stale-profile"].ok)
        self.assertTrue(any("days old" in w for w in results["stale-profile"].warnings))

        self.assertFalse(results["missing-profile"].ok)
        self.assertTrue(any("not found" in e for e in results["missing-profile"].errors))

        # CLI `baton roster --check --json` exits 1 because missing-profile failed.
        proc = self._run_baton(
            ["roster", "--check", "--json"],
            cwd=tmp_dir, roster=roster_path,
        )
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])

    def test_roster_init_uses_private_modes_under_umask_002(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-roster-") as directory:
            home = Path(directory).resolve()
            account = pwd.getpwuid(os.getuid())
            with patch("agent_baton.roster._account_home", return_value=home), patch(
                "agent_baton.roster.grp.getgrgid", return_value=SimpleNamespace(gr_mem=[])
            ), patch("agent_baton.roster.pwd.getpwall", return_value=[account]):
                old_umask = os.umask(0o002)
                try:
                    path, created = init_roster()
                    self.assertTrue(created)
                    self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    config = path.parent.parent
                    config.chmod(0o775)
                    with patch("agent_baton.roster.os.getgid", return_value=config.stat().st_gid):
                        self.assertEqual(operator_roster_path(), path)
                finally:
                    os.umask(old_umask)

    def test_operator_roster_rejects_other_account_write_access(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-roster-") as directory:
            path = self._operator_roster(Path(directory))
            init_roster(path)
            config = path.parent.parent
            with patch("agent_baton.roster.default_roster_path", return_value=path):
                for candidate, mode in ((config, 0o777), (path.parent, 0o770), (path, 0o620)):
                    with self.subTest(candidate=candidate):
                        original = stat.S_IMODE(candidate.stat().st_mode)
                        candidate.chmod(mode)
                        with self.assertRaisesRegex(RosterError, "private to write"):
                            operator_roster_path()
                        candidate.chmod(original)

                config.chmod(0o775)
                gid = config.stat().st_gid
                other = SimpleNamespace(pw_uid=os.getuid() + 1, pw_gid=gid)
                with patch("agent_baton.roster.os.getgid", return_value=gid):
                    for members, accounts in ((["other-account"], []), ([], [other])):
                        with self.subTest(group_members=members), patch(
                            "agent_baton.roster.grp.getgrgid", return_value=SimpleNamespace(gr_mem=members)
                        ), patch("agent_baton.roster.pwd.getpwall", return_value=accounts):
                            with self.assertRaisesRegex(RosterError, "private to write"):
                                operator_roster_path()

    def test_operator_roster_accepts_owned_config_symlink(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-roster-") as directory:
            home = Path(directory).resolve()
            dotfiles = home / "dotfiles"
            dotfiles.mkdir(mode=0o700)
            config = dotfiles / "config"
            config.mkdir(mode=0o700)
            (home / ".config").symlink_to(config, target_is_directory=True)

            with patch("agent_baton.roster._account_home", return_value=home):
                path, created = init_roster()
                self.assertTrue(created)
                self.assertEqual(path, config / "agent-baton" / "roster.json")
                self.assertEqual(operator_roster_path(), path)

                config.chmod(0o702)
                with self.assertRaisesRegex(RosterError, "private to write"):
                    operator_roster_path()
                config.chmod(0o700)

                dotfiles.chmod(0o702)
                with self.assertRaisesRegex(RosterError, "untrusted parent"):
                    operator_roster_path()

    def test_cli_rejects_config_symlink_into_target_repo(self) -> None:
        tmp, root = create_temp_git_repo()
        self.addCleanup(tmp.cleanup)
        repo_config = root / "config"
        repo_config.mkdir(mode=0o700)
        with tempfile.TemporaryDirectory(prefix="baton-roster-") as directory:
            link = Path(directory) / ".config"
            link.symlink_to(repo_config, target_is_directory=True)
            roster_path = link / "agent-baton" / "roster.json"
            for args in (["spawn", "T1", "--profile", "example", "--dry-run"], ["roster", "--check"], ["roster", "--init"]):
                with self.subTest(args=args):
                    proc = self._run_baton(args, cwd=root, roster=roster_path)
                    self.assertEqual(proc.returncode, 1)
                    self.assertIn("outside the target repository", proc.stderr)
            self.assertFalse(roster_path.exists())

    def test_cli_launch_and_probes_use_only_operator_roster(self) -> None:
        tmp, root = create_temp_git_repo()
        self.addCleanup(tmp.cleanup)
        other_roster = root / "alternate.json"
        env = {
            **os.environ,
            "BATON_ROSTER_PATH": str(other_roster),
            "XDG_CONFIG_HOME": str(root),
            "HOME": str(root),
        }
        operator_path = default_roster_path()
        with patch.dict(os.environ, env):
            self.assertEqual(default_roster_path(), operator_path)

        for args in (
            ["spawn", "T1", "--profile", "example", "--roster", str(other_roster)],
            ["roster", "--check", "--roster", str(other_roster)],
            ["roster", "--init", "--roster", str(other_roster)],
        ):
            with self.subTest(args=args):
                result = self._run_baton(args, cwd=root, env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--roster", result.stderr)
        self.assertFalse(other_roster.exists())

    def test_worker_guard_and_early_stdin_close(self) -> None:
        tmp, root = create_temp_git_repo()
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)
        init_repo(repo)
        with tempfile.TemporaryDirectory(prefix="baton-worker-") as worker_dir:
            worker = Path(worker_dir) / "guard-probe.py"
            worker.write_text(
                "import os, subprocess, sys\n"
                "os.close(0)\n"
                "print('worker=' + os.environ.get('BATON_WORKER', ''))\n"
                "for args in ("
                "['spawn', 'T2', '--profile', 'test', '--dry-run'], "
                "['recover', 'T2', '--reason', 'guard test'], ['cleanup', 'T2']):\n"
                "    result = subprocess.run([sys.executable, sys.argv[1], *args],"
                " capture_output=True, text=True)\n"
                "    print(args[0], result.returncode, result.stderr.strip())\n"
                "sys.exit(7)\n"
            )
            roster_path = Path(worker_dir) / "roster.json"
            roster_path.write_text(json.dumps({"profiles": {"test": {
                "binary": sys.executable,
                "model": "fake",
                "headless_args": [str(worker), str(BIN_BATON)],
                "prompt_mode": "stdin",
                "cwd_mode": "worktree",
                "env": {"BATON_WORKER": "other"},
            }}}))
            profile = load_roster(roster_path).profiles_by_name["test"]
            plan = build_spawn_plan(repo, "T1", profile, extra_prompt="x" * 1_000_000)
            self.assertEqual(plan.cwd, repo.worktree_for("T1"))
            self.assertFalse(plan.cwd.exists())
            _, rc = execute_spawn(plan)
            self.assertEqual(rc, 7)
            self.assertEqual(read_lock(repo, "T1").phase, "active")
            log_text = plan.log_path.read_text()
            self.assertIn("worker=T1", log_text)
            for command in ("spawn", "recover", "cleanup"):
                self.assertIn(f"{command} 1 baton: error: '{command}' is a coordinator-only", log_text)

    def test_launch_failure_rolls_back_fresh_and_resumed_claims(self) -> None:
        tmp, root = create_temp_git_repo()
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)
        init_repo(repo)
        with tempfile.TemporaryDirectory(prefix="baton-worker-") as worker_dir:
            worker = self._write_fake_worker_cli(Path(worker_dir))
            roster_path = Path(worker_dir) / "roster.json"
            roster_path.write_text(json.dumps({"profiles": {"test": {
                "binary": str(worker), "model": "fake", "headless_args": [],
            }}}))
            profile = load_roster(roster_path).profiles_by_name["test"]
            for resume in (False, True):
                with self.subTest(resume=resume):
                    if resume:
                        claim_task(repo, "T1")
                        pass_task(repo, "T1", note="Handoff notes")
                    self._write_fake_worker_cli(Path(worker_dir))
                    plan = build_spawn_plan(repo, "T1", profile, resume=resume)
                    worker.unlink()
                    with self.assertRaisesRegex(RosterError, "Could not launch"):
                        execute_spawn(plan)
                    state = inspect_task_state(repo, "T1", "main")
                    self.assertEqual(state.state, "PASSED" if resume else "UNCLAIMED")
                    self.assertEqual((state.worktree_exists, state.branch_exists), (resume, resume))

    def test_worker_prompt_uses_venv_guidance_only_when_python_exists(self) -> None:
        tmp, root = create_temp_git_repo()
        self.addCleanup(tmp.cleanup)
        repo = discover_repo(root)
        init_repo(repo)
        with tempfile.TemporaryDirectory(prefix="baton-worker-") as directory:
            roster_path = Path(directory) / "roster.json"
            roster_path.write_text(json.dumps({"profiles": {"test": {
                "binary": sys.executable, "model": "fake", "headless_args": [],
            }}}))
            profile = load_roster(roster_path).profiles_by_name["test"]
            python = repo.main_root / ".venv" / "bin" / "python"
            python.parent.mkdir(parents=True)

            prompt = build_spawn_plan(repo, "T1", profile).prompt
            self.assertNotIn(".venv", prompt)
            self.assertNotIn("PYTHONPATH", prompt)
            self.assertIn("gitignored shared assets listed in `BOARD.md`", prompt)
            self.assertIn(f"use paths under `{repo.main_root}`", prompt)

            python.touch()
            prompt = build_spawn_plan(repo, "T1", profile).prompt
            self.assertIn(f"Use `PYTHONPATH=.` when invoking `{python}`", prompt)

    def test_spawn_preflight_dry_run_foreground_and_background(self) -> None:
        tmp_repo, root = create_temp_git_repo()
        tmp_cfg = tempfile.TemporaryDirectory(prefix="baton-spawn-")
        self.addCleanup(tmp_repo.cleanup)
        self.addCleanup(tmp_cfg.cleanup)

        repo = discover_repo(root)
        init_repo(repo)
        repo.board_path.write_text(
            make_board_md(
                [
                    ("T1", "Core", "`app/core.py`", "—", "pytest"),
                    ("T2", "Blocked", "`app/other.py`", "`T1`", "pytest"),
                ]
            ),
            encoding="utf-8",
        )
        run_git(["add", "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore"], cwd=root)
        run_git(["commit", "-m", "init"], cwd=root)

        cfg_dir = Path(tmp_cfg.name)
        fake_bin = self._write_fake_worker_cli(cfg_dir)
        roster_path = self._operator_roster(cfg_dir)
        roster_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "profiles": {
                        "fake-arg": {
                            "lab": "claude",
                            "agent": "claude",
                            "binary": str(fake_bin),
                            "model": "opus-5.5",
                            "effort": "high",
                            "headless_args": [
                                "-p",
                                "--model",
                                "{model}",
                                "--effort",
                                "{effort}",
                                "--dir",
                                "{main_root}",
                            ],
                            "prompt_mode": "arg",
                            "verified_utc": "2026-12-04T00:00:00Z",
                        },
                        "fake-stdin": {
                            "lab": "codex",
                            "agent": "codex",
                            "binary": str(fake_bin),
                            "model": "gpt-6.2-astra",
                            "effort": "high",
                            "headless_args": ["exec", "-m", "{model}"],
                            "prompt_mode": "stdin",
                            "cwd_mode": "worktree",
                            "verified_utc": "2026-12-04T00:00:00Z",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        roster_path.chmod(0o600)

        # Pre-flight blocks spawning T2 while T1 is not done/merged.
        roster = load_roster(roster_path)
        with self.assertRaises(StateError):
            build_spawn_plan(repo, "T2", roster.profiles_by_name["fake-arg"])

        # Dry-run CLI outputs resolved argv, cwd, log_path without creating log file.
        r_dry = self._run_baton(
            [
                "spawn",
                "T1",
                "--profile",
                "fake-arg",
                "--dry-run",
                "--json",
            ],
            cwd=root, roster=roster_path,
        )
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        dry_plan = json.loads(r_dry.stdout)
        self.assertEqual(dry_plan["task_id"], "T1")
        self.assertEqual(dry_plan["argv"][0], str(fake_bin))
        self.assertIn("opus-5.5", dry_plan["argv"])
        fresh_prompt = dry_plan["argv"][-1]
        self.assertTrue(fresh_prompt.startswith("Execute task `T1`"))
        self.assertIn("already claimed this task", fresh_prompt)
        self.assertNotIn("resuming a passed task", fresh_prompt)
        self.assertNotIn(".handoff/reports/T1.md", fresh_prompt)
        self.assertFalse((root / ".handoff" / "logs" / "T1.log").exists())

        # Foreground spawn runs fake worker and writes banner + output to .handoff/logs/T1.log.
        r_fg = self._run_baton(
            [
                "spawn",
                "T1",
                "--profile",
                "fake-arg",
                "--prompt",
                "Focus on edge cases.",
            ],
            cwd=root, roster=roster_path,
        )
        self.assertEqual(r_fg.returncode, 0, r_fg.stderr)
        log_text = (root / ".handoff" / "logs" / "T1.log").read_text(encoding="utf-8")
        self.assertIn("=== baton spawn T1 ===", log_text)
        self.assertIn("Focus on edge cases.", log_text)
        self.assertIn("ARGV=", log_text)

        pass_task(repo, "T1", note="Handoff notes")

        r_resume = self._run_baton(
            ["spawn", "T1", "--profile", "fake-arg", "--dry-run", "--json", "--resume"],
            cwd=root, roster=roster_path,
        )
        self.assertEqual(r_resume.returncode, 0, r_resume.stderr)
        resume_prompt = json.loads(r_resume.stdout)["argv"][-1]
        self.assertTrue(resume_prompt.startswith("You are resuming a passed task `T1`."))
        self.assertIn(f"Read `{repo.report_for('T1')}` first for prior handoff notes", resume_prompt)
        self.assertIn("Before editing, inspect existing commits and any uncommitted WIP on `agent/T1`", resume_prompt)
        self.assertIn(f"in `{repo.worktree_for('T1')}`", resume_prompt)

        # Background spawn with stdin prompt_mode launches cleanly and writes STDIN to log.
        r_bg = self._run_baton(
            [
                "spawn",
                "T1",
                "--profile",
                "fake-stdin",
                "--background",
                "--resume",
            ],
            cwd=root, roster=roster_path,
        )
        self.assertEqual(r_bg.returncode, 0, r_bg.stderr)
        # Wait briefly for detached tiny python script to flush log.
        resume_start = "STDIN=You are resuming a passed task `T1`."
        for _ in range(30):
            if resume_start in repo.log_for("T1").read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        self.assertIn(
            resume_start,
            repo.log_for("T1").read_text(encoding="utf-8"),
        )

        self.assertIn(f"CWD={repo.worktree_for('T1')}", repo.log_for("T1").read_text())

        # Once T1 is locked (ACTIVE), spawning T1 again is refused by pre-flight check.
        self.assertEqual(inspect_task_state(repo, "T1", "main").state, "ACTIVE")
        r_locked = self._run_baton(
            ["spawn", "T1", "--profile", "fake-arg", "--dry-run"],
            cwd=root, roster=roster_path,
        )
        self.assertEqual(r_locked.returncode, 1)
        self.assertIn("ACTIVE", r_locked.stderr)

    def test_invalid_roster_schema_raises(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="baton-bad-roster-")
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name) / "roster.json"
        p.write_text(json.dumps({"version": 1, "profiles": {"bad": {"binary": "x"}}}), encoding="utf-8")
        with self.assertRaises(RosterError):
            load_roster(p)

        # Non-boolean enabled or non-list strengths also raise cleanly.
        p.write_text(
            json.dumps(
                {
                    "version": 1,
                    "profiles": {
                        "bad-enabled": {
                            "binary": "x",
                            "model": "m",
                            "headless_args": [],
                            "enabled": "yes",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(RosterError):
            load_roster(p)

    def test_legacy_sandbox_flags_require_explicit_launch_arguments(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-roster-") as directory:
            path = Path(directory) / "roster.json"
            profile = {
                "binary": sys.executable,
                "model": "fake",
                "headless_args": ["--example"],
                "sandbox_flags": ["--sandbox"],
            }
            path.write_text(json.dumps({"profiles": {"fake": profile}}))
            with self.assertRaisesRegex(RosterError, "move 'sandbox_flags' into 'headless_args'"):
                load_roster(path)

            profile["headless_args"].append("--sandbox")
            path.write_text(json.dumps({"profiles": {"fake": profile}}))
            parsed = load_roster(path).profiles_by_name["fake"]
            self.assertEqual(parsed.headless_args, ("--example", "--sandbox"))
            self.assertNotIn("sandbox_flags", parsed.to_dict())

    def test_disabled_profile_skipped_by_check_and_blocked_by_spawn(self) -> None:
        tmp_repo, root = create_temp_git_repo()
        tmp_cfg = tempfile.TemporaryDirectory(prefix="baton-disabled-")
        self.addCleanup(tmp_repo.cleanup)
        self.addCleanup(tmp_cfg.cleanup)

        repo = discover_repo(root)
        init_repo(repo)
        repo.board_path.write_text(
            make_board_md([("T1", "Core", "`app/core.py`", "—", "pytest")]),
            encoding="utf-8",
        )
        run_git(["add", "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".gitignore"], cwd=root)
        run_git(["commit", "-m", "init"], cwd=root)

        cfg_dir = Path(tmp_cfg.name)
        fake_bin = self._write_fake_worker_cli(cfg_dir)
        roster_path = self._operator_roster(cfg_dir)
        roster_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "profiles": {
                        "active-prof": {
                            "enabled": True,
                            "lab": "claude",
                            "binary": str(fake_bin),
                            "model": "opus-5.5",
                            "effort": "high",
                            "strengths": ["architecture", "edge cases"],
                            "headless_args": ["-p"],
                            "verified_utc": "2026-12-04T00:00:00Z",
                        },
                        "quota-off": {
                            "enabled": False,
                            "lab": "codex",
                            "binary": str(cfg_dir / "nonexistent-binary"),
                            "model": "gpt-6.2-sol",
                            "headless_args": ["exec"],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        roster_path.chmod(0o600)

        # `baton roster --check` passes (exit 0) even though disabled profile has missing binary.
        r_chk = self._run_baton(
            ["roster", "--check", "--json"],
            cwd=root,
            roster=roster_path,
        )
        self.assertEqual(r_chk.returncode, 0, r_chk.stderr)
        payload = json.loads(r_chk.stdout)
        self.assertTrue(payload["ok"])
        by_name = {p["name"]: p for p in payload["profiles"]}
        self.assertFalse(by_name["quota-off"]["enabled"])

        # `baton roster` displays strengths & [DISABLED] cleanly.
        r_list = self._run_baton(["roster", "--roster", str(roster_path)], cwd=root)
        self.assertEqual(r_list.returncode, 0, r_list.stderr)
        self.assertIn("strengths=[architecture, edge cases]", r_list.stdout)
        self.assertIn("[DISABLED]", r_list.stdout)

        # `baton spawn` refuses a disabled profile cleanly.
        r_spawn = self._run_baton(
            ["spawn", "T1", "--profile", "quota-off", "--dry-run"],
            cwd=root, roster=roster_path,
        )
        self.assertEqual(r_spawn.returncode, 1)
        self.assertIn("disabled", r_spawn.stderr)

    def test_starter_template_gemini_prompt_and_local_bin_path(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="baton-starter-tpl-")
        self.addCleanup(tmp.cleanup)
        roster_path = self._operator_roster(Path(tmp.name))
        init_roster(roster_path)
        roster = load_roster(roster_path)

        for profile in roster.profiles:
            env_map = dict(profile.env)
            self.assertIn("$HOME/.local/bin", env_map.get("PATH", ""), profile.name)

        gemini = {p.name: p for p in roster.profiles}["gemini-high"]
        self.assertEqual(gemini.prompt_mode, "placeholder")
        self.assertIn("-p={prompt}", gemini.headless_args)
        self.assertLess(
            gemini.headless_args.index("--model"),
            gemini.headless_args.index("-p={prompt}"),
        )


if __name__ == "__main__":
    unittest.main()
