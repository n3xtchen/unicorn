#!/usr/bin/env python3
"""Automated tests for hc-session using fake stdin, env vars, mock hc, and node."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
AGY_HOOK = TOOL_DIR / "agy-hook.sh"
CLI_SCRIPT = TOOL_DIR / "hc_session.py"
INSTALL_SH = TOOL_DIR / "install.sh"
UNINSTALL_SH = TOOL_DIR / "uninstall.sh"
PI_EXT = TOOL_DIR / "pi-hc-session.ts"


def expected_record_file(cache_dir: Path, socket_val: str, terminal_id: str) -> Path:
    sock_hash = hashlib.sha256(socket_val.encode("utf-8")).hexdigest()[:16]
    return cache_dir / f"{sock_hash}__{terminal_id}.json"


class HcSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hc-session-test-")
        self.root = Path(self.tmp.name)
        self.cache_dir = self.root / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.sock_a = "/tmp/hc-test-a.sock"
        self.sock_b = "/tmp/hc-test-b.sock"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_mock_hc(self, payload: dict | str, returncode: int = 0) -> Path:
        mock = self.root / f"mock-hc-{time.monotonic_ns()}"
        text = payload if isinstance(payload, str) else json.dumps(payload)
        body = f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(text)}\nexit {returncode}\n"
        mock.write_text(body, encoding="utf-8")
        mock.chmod(mock.stat().st_mode | stat.S_IXUSR)
        return mock

    def run_agy_hook(
        self,
        stdin_text: str,
        env_overrides: dict[str, str],
        shell_bin: str = "/bin/sh",
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HC_SESSION_CACHE_DIR"] = str(self.cache_dir)
        for k in (
            "HC_TERMINAL_ID",
            "HC_TERMINAL_SOCKET",
            "HC_SOCKET",
            "HC_SESSION",
            "XDG_RUNTIME_DIR",
            "XDG_STATE_HOME",
            "HC_SESSION_AGENT_PID",
        ):
            env.pop(k, None)
        env.update(env_overrides)
        return subprocess.run(
            [shell_bin, str(AGY_HOOK)],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )

    def run_cli(
        self, args: list[str], env_overrides: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HC_SESSION_CACHE_DIR"] = str(self.cache_dir)
        for k in (
            "HC_TERMINAL_SOCKET",
            "HC_SOCKET",
            "HC_SESSION",
            "XDG_RUNTIME_DIR",
            "XDG_STATE_HOME",
            "HC_BIN",
        ):
            env.pop(k, None)
        env.update(env_overrides)
        return subprocess.run(
            [sys.executable, str(CLI_SCRIPT), *args],
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )

    def test_agy_hook_skips_without_hc_terminal_id(self) -> None:
        res = self.run_agy_hook(
            json.dumps({"conversationId": "conv-1", "cwd": "/tmp/work"}),
            {"HC_SESSION_AGENT_PID": str(os.getpid())},
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "{}\n")
        self.assertEqual(list(self.cache_dir.glob("*.json")), [])

    def test_agy_hook_skips_without_conversation_id(self) -> None:
        res = self.run_agy_hook(
            json.dumps({"cwd": "/tmp/work"}),
            {
                "HC_TERMINAL_ID": "t1",
                "HC_TERMINAL_SOCKET": self.sock_a,
                "HC_SESSION_AGENT_PID": str(os.getpid()),
            },
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "{}\n")
        self.assertEqual(list(self.cache_dir.glob("*.json")), [])

    def test_agy_hook_handles_invalid_json(self) -> None:
        res = self.run_agy_hook(
            "{not valid json",
            {
                "HC_TERMINAL_ID": "t1",
                "HC_TERMINAL_SOCKET": self.sock_a,
                "HC_SESSION_AGENT_PID": str(os.getpid()),
            },
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "{}\n")
        self.assertEqual(list(self.cache_dir.glob("*.json")), [])

    def test_agy_hook_rejects_zero_and_leading_zero_pids(self) -> None:
        for bad_pid in ("0", "0123", "abc", "-1"):
            res = self.run_agy_hook(
                json.dumps({"conversationId": "conv-bad", "cwd": "/repo"}),
                {
                    "HC_TERMINAL_ID": "t-bad",
                    "HC_TERMINAL_SOCKET": self.sock_a,
                    "HC_SESSION_AGENT_PID": bad_pid,
                },
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout, "{}\n")
        self.assertEqual(list(self.cache_dir.glob("*.json")), [])
        log = (self.cache_dir / "error.log").read_text("utf-8")
        self.assertIn("invalid agent pid: 0", log)
        self.assertIn("invalid agent pid: 0123", log)

    def test_agy_hook_writes_record_dedups_and_isolates_sockets(self) -> None:
        my_pid = os.getpid()
        res_a = self.run_agy_hook(
            json.dumps({"conversationId": "conv-a", "cwd": "/repo/a"}),
            {
                "HC_TERMINAL_ID": "t1",
                "HC_TERMINAL_SOCKET": self.sock_a,
                "HC_SESSION_AGENT_PID": str(my_pid),
            },
        )
        res_b = self.run_agy_hook(
            json.dumps({"conversationId": "conv-b", "cwd": "/repo/b"}),
            {
                "HC_TERMINAL_ID": "t1",
                "HC_TERMINAL_SOCKET": self.sock_b,
                "HC_SESSION_AGENT_PID": str(my_pid),
            },
        )
        self.assertEqual(res_a.stdout, "{}\n")
        self.assertEqual(res_b.stdout, "{}\n")

        path_a = expected_record_file(self.cache_dir, self.sock_a, "t1")
        rec_a = json.loads(path_a.read_text("utf-8"))
        rec_b = json.loads(expected_record_file(self.cache_dir, self.sock_b, "t1").read_text("utf-8"))
        self.assertEqual(rec_a["session_id"], "conv-a")
        self.assertEqual(rec_a["agent"], "agy")
        self.assertEqual(rec_a["pid"], my_pid)
        self.assertEqual(rec_a["terminal_id"], "t1")
        self.assertEqual(rec_a["cwd"], "/repo/a")
        self.assertTrue(rec_a["updated_at"].endswith("Z"))
        self.assertEqual(rec_b["session_id"], "conv-b")

        # Duplicate PreInvocation call should not rewrite file (inode + mtime unchanged).
        before_stat = path_a.stat()
        time.sleep(0.02)
        self.run_agy_hook(
            json.dumps({"conversationId": "conv-a", "cwd": "/repo/a"}),
            {
                "HC_TERMINAL_ID": "t1",
                "HC_TERMINAL_SOCKET": self.sock_a,
                "HC_SESSION_AGENT_PID": str(my_pid),
            },
        )
        after_stat = path_a.stat()
        self.assertEqual(before_stat.st_ino, after_stat.st_ino)
        self.assertEqual(before_stat.st_mtime_ns, after_stat.st_mtime_ns)

        # Updated conversationId should overwrite.
        self.run_agy_hook(
            json.dumps({"conversationId": "conv-a2", "cwd": "/repo/a"}),
            {
                "HC_TERMINAL_ID": "t1",
                "HC_TERMINAL_SOCKET": self.sock_a,
                "HC_SESSION_AGENT_PID": str(my_pid),
            },
        )
        self.assertEqual(json.loads(path_a.read_text("utf-8"))["session_id"], "conv-a2")

    def test_agy_hook_cwd_fallback_workspace_paths_and_empty(self) -> None:
        my_pid = os.getpid()
        self.run_agy_hook(
            json.dumps({"conversationId": "c1", "workspacePaths": ["/ws/one"]}),
            {
                "HC_TERMINAL_ID": "t-ws",
                "HC_TERMINAL_SOCKET": self.sock_a,
                "HC_SESSION_AGENT_PID": str(my_pid),
            },
        )
        rec = json.loads(expected_record_file(self.cache_dir, self.sock_a, "t-ws").read_text("utf-8"))
        self.assertEqual(rec["cwd"], "/ws/one")

        self.run_agy_hook(
            json.dumps({"conversationId": "c2"}),
            {
                "HC_TERMINAL_ID": "t-nocwd",
                "HC_TERMINAL_SOCKET": self.sock_a,
                "HC_SESSION_AGENT_PID": str(my_pid),
            },
        )
        rec2 = json.loads(expected_record_file(self.cache_dir, self.sock_a, "t-nocwd").read_text("utf-8"))
        self.assertEqual(rec2["cwd"], "")

    def test_agy_hook_python3_fallback_without_jq(self) -> None:
        # Build a PATH without jq so agy-hook.sh takes the single-process python3 path.
        bin_no_jq = self.root / "bin-no-jq"
        bin_no_jq.mkdir()
        for tool in ("python3", "shasum", "sha256sum", "tr", "cut", "date", "ps", "mktemp", "mv", "rm", "mkdir", "cat"):
            found = shutil.which(tool)
            if found:
                (bin_no_jq / tool).symlink_to(found)

        res = self.run_agy_hook(
            json.dumps({"conversationId": "conv-py", "cwd": "/repo/py\twith space"}),
            {
                "PATH": str(bin_no_jq),
                "HC_TERMINAL_ID": "t-py",
                "HC_TERMINAL_SOCKET": self.sock_a,
                "HC_SESSION_AGENT_PID": str(os.getpid()),
            },
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "{}\n")
        rec = json.loads(expected_record_file(self.cache_dir, self.sock_a, "t-py").read_text("utf-8"))
        self.assertEqual(rec["session_id"], "conv-py")
        self.assertEqual(rec["cwd"], "/repo/py\twith space")

    def test_agy_hook_dash_compatibility(self) -> None:
        dash = shutil.which("dash")
        if not dash:
            self.skipTest("dash not installed")
        res = self.run_agy_hook(
            json.dumps({"conversationId": "conv-dash", "cwd": "/repo/dash"}),
            {
                "HC_TERMINAL_ID": "t-dash",
                "HC_TERMINAL_SOCKET": self.sock_a,
                "HC_SESSION_AGENT_PID": str(os.getpid()),
            },
            shell_bin=dash,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "{}\n")
        rec = json.loads(expected_record_file(self.cache_dir, self.sock_a, "t-dash").read_text("utf-8"))
        self.assertEqual(rec["session_id"], "conv-dash")

    def test_default_socket_alignment_between_hook_and_cli(self) -> None:
        my_pid = os.getpid()
        xdg_state = self.root / "xdg-state"
        res_hook = self.run_agy_hook(
            json.dumps({"conversationId": "conv-default", "cwd": "/repo"}),
            {
                "HC_TERMINAL_ID": "t-def",
                "HC_SESSION_AGENT_PID": str(my_pid),
                "XDG_STATE_HOME": str(xdg_state),
            },
        )
        self.assertEqual(res_hook.stdout, "{}\n")
        hc_ok = self.make_mock_hc({"state": "live", "pid": my_pid, "foreground": {"pid": my_pid}})
        res_cli = self.run_cli(
            ["get", "t-def"],
            {"XDG_STATE_HOME": str(xdg_state), "HC_BIN": str(hc_ok)},
        )
        self.assertEqual(res_cli.returncode, 0, res_cli.stderr)
        self.assertEqual(json.loads(res_cli.stdout)["session_id"], "conv-default")

    def test_nested_call_does_not_overwrite_parent(self) -> None:
        parent_pid = os.getpid()
        rec_file = expected_record_file(self.cache_dir, self.sock_a, "t9")
        rec_file.write_text(
            json.dumps(
                {
                    "agent": "agy",
                    "session_id": "parent-session",
                    "terminal_id": "t9",
                    "pid": parent_pid,
                    "cwd": "/repo",
                    "updated_at": "2026-01-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        code = f"""
import json, os, subprocess
child_pid = os.getpid()
env = os.environ.copy()
env["HC_SESSION_CACHE_DIR"] = {str(self.cache_dir)!r}
env["HC_TERMINAL_ID"] = "t9"
env["HC_TERMINAL_SOCKET"] = {self.sock_a!r}
env["HC_SESSION_AGENT_PID"] = str(child_pid)
r = subprocess.run(
    ["/bin/sh", {str(AGY_HOOK)!r}],
    input=json.dumps({{"conversationId": "child-session", "cwd": "/repo"}}),
    text=True,
    capture_output=True,
    env=env,
    check=True,
)
assert r.stdout == "{{}}\\n"
"""
        subprocess.run([sys.executable, "-c", code], check=True)
        after = json.loads(rec_file.read_text("utf-8"))
        self.assertEqual(after["session_id"], "parent-session")
        self.assertEqual(after["pid"], parent_pid)

    def test_cli_validation_matrix_and_socket_flag(self) -> None:
        my_pid = os.getpid()
        rec_a = expected_record_file(self.cache_dir, self.sock_a, "t10")
        rec_a.write_text(
            json.dumps(
                {
                    "agent": "pi",
                    "session_id": "pi-sess-a",
                    "terminal_id": "t10",
                    "pid": my_pid,
                    "cwd": "/repo",
                    "updated_at": "2026-01-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        hc_ok = self.make_mock_hc({"state": "live", "pid": my_pid, "foreground": {"pid": my_pid}})

        # Match via --socket override.
        res_ok = self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_ok)})
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertEqual(json.loads(res_ok.stdout)["session_id"], "pi-sess-a")

        # Isolated socket B does not return socket A's record.
        res_iso = self.run_cli(["get", "t10", "--socket", self.sock_b], {"HC_BIN": str(hc_ok)})
        self.assertNotEqual(res_iso.returncode, 0)

        # foreground.pid is a descendant of record.pid -> allowed.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        try:
            hc_child = self.make_mock_hc({"state": "live", "pid": my_pid, "foreground": {"pid": child.pid}})
            res_desc = self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_child)})
            self.assertEqual(res_desc.returncode, 0, res_desc.stderr)
        finally:
            child.terminate()
            child.wait(timeout=5)

        # state != live -> rejected.
        hc_dead = self.make_mock_hc({"state": "finished", "pid": my_pid, "foreground": {"pid": my_pid}})
        self.assertNotEqual(
            self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_dead)}).returncode,
            0,
        )

        # hc error / bad json -> rejected.
        hc_err = self.make_mock_hc({"error": "not_found"}, returncode=3)
        self.assertNotEqual(
            self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_err)}).returncode,
            0,
        )
        hc_bad_json = self.make_mock_hc("{bad json", returncode=0)
        self.assertNotEqual(
            self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_bad_json)}).returncode,
            0,
        )

        # Mismatched foreground pid -> rejected.
        hc_mismatch = self.make_mock_hc({"state": "live", "pid": 999998, "foreground": {"pid": 999999}})
        self.assertNotEqual(
            self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_mismatch)}).returncode,
            0,
        )

        # Missing foreground -> fallback to root pid check.
        hc_no_fg = self.make_mock_hc({"state": "live", "pid": my_pid})
        self.assertEqual(
            self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_no_fg)}).returncode,
            0,
        )
        hc_no_fg_bad = self.make_mock_hc({"state": "live", "pid": 999999})
        self.assertNotEqual(
            self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_no_fg_bad)}).returncode,
            0,
        )

        # hc unavailable in PATH -> degrades to pid-alive check.
        res_no_hc = self.run_cli(
            ["get", "t10", "--socket", self.sock_a],
            {"PATH": "/nonexistent-dir"},
        )
        self.assertEqual(res_no_hc.returncode, 0, res_no_hc.stderr)

        # Exited pid -> rejected.
        rec_a.write_text(
            json.dumps(
                {
                    "agent": "pi",
                    "session_id": "pi-sess-dead",
                    "terminal_id": "t10",
                    "pid": 99999999,
                    "cwd": "/repo",
                    "updated_at": "2026-01-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        self.assertNotEqual(
            self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_ok)}).returncode,
            0,
        )

        # Corrupt record / terminal_id mismatch -> rejected.
        rec_a.write_text("{corrupt", encoding="utf-8")
        self.assertNotEqual(
            self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_ok)}).returncode,
            0,
        )
        rec_a.write_text(
            json.dumps(
                {
                    "agent": "pi",
                    "session_id": "wrong-tid",
                    "terminal_id": "other",
                    "pid": my_pid,
                    "cwd": "/repo",
                    "updated_at": "2026-01-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        self.assertNotEqual(
            self.run_cli(["get", "t10", "--socket", self.sock_a], {"HC_BIN": str(hc_ok)}).returncode,
            0,
        )

    def test_cli_wait_succeeds_timeout_and_rejects_bad_values(self) -> None:
        my_pid = os.getpid()
        hc_ok = self.make_mock_hc({"state": "live", "pid": my_pid, "foreground": {"pid": my_pid}})

        # Timeout returns non-zero.
        res = self.run_cli(
            ["get", "missing-tid", "--wait", "0.2"],
            {"HC_TERMINAL_SOCKET": self.sock_a, "HC_BIN": str(hc_ok)},
        )
        self.assertNotEqual(res.returncode, 0)

        # Bad --wait values return exit code 2 immediately (no infinite loop).
        for bad_wait in ("-1", "nan", "inf", "-inf"):
            res_bad = self.run_cli(
                ["get", "missing-tid", "--wait", bad_wait],
                {"HC_TERMINAL_SOCKET": self.sock_a, "HC_BIN": str(hc_ok)},
            )
            self.assertEqual(res_bad.returncode, 2, f"--wait {bad_wait} -> {res_bad.returncode}")

        # Record written while waiting -> succeeds.
        rec_file = expected_record_file(self.cache_dir, self.sock_a, "t-wait")

        def writer() -> None:
            time.sleep(0.15)
            rec_file.write_text(
                json.dumps(
                    {
                        "agent": "agy",
                        "session_id": "late-sess",
                        "terminal_id": "t-wait",
                        "pid": my_pid,
                        "cwd": "/repo",
                        "updated_at": "2026-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )

        t = threading.Thread(target=writer)
        t.start()
        try:
            res_wait = self.run_cli(
                ["get", "t-wait", "--wait", "2.0"],
                {"HC_TERMINAL_SOCKET": self.sock_a, "HC_BIN": str(hc_ok)},
            )
            self.assertEqual(res_wait.returncode, 0, res_wait.stderr)
            self.assertEqual(json.loads(res_wait.stdout)["session_id"], "late-sess")
        finally:
            t.join(timeout=5)

    def test_install_and_uninstall_preserve_hooks_mode_symlink_and_quotes(self) -> None:
        # Directory path containing both a space and a single quote.
        special_root = self.root / "dir with 'quote'"
        bin_dir = special_root / "bin"
        hooks_dir = special_root / "hooks"
        pi_ext_dir = special_root / "pi-ext"
        real_hooks_cfg = special_root / "real-hooks.json"
        hooks_cfg_link = special_root / "hooks.json"
        special_root.mkdir(parents=True)

        original = {"existing-group": {"PreInvocation": [{"type": "command", "command": "echo ok"}]}}
        real_hooks_cfg.write_text(json.dumps(original, indent=2), encoding="utf-8")
        real_hooks_cfg.chmod(0o644)
        hooks_cfg_link.symlink_to(real_hooks_cfg)

        env = os.environ.copy()
        env.update(
            {
                "HC_SESSION_BIN_DIR": str(bin_dir),
                "HC_SESSION_HOOKS_CONFIG": str(hooks_cfg_link),
                "HC_SESSION_HOOKS_DIR": str(hooks_dir),
                "HC_SESSION_PI_EXT_DIR": str(pi_ext_dir),
            }
        )

        # Dry run makes no changes.
        subprocess.run(["/bin/sh", str(INSTALL_SH), "--dry-run"], env=env, check=True, capture_output=True)
        self.assertFalse((bin_dir / "hc-session").exists())
        self.assertEqual(json.loads(real_hooks_cfg.read_text("utf-8")), original)

        # Install twice (idempotent).
        subprocess.run(["/bin/sh", str(INSTALL_SH)], env=env, check=True, capture_output=True)
        subprocess.run(["/bin/sh", str(INSTALL_SH)], env=env, check=True, capture_output=True)

        # Symlink preserved and mode preserved (0644).
        self.assertTrue(hooks_cfg_link.is_symlink())
        self.assertEqual(stat.S_IMODE(real_hooks_cfg.stat().st_mode), 0o644)

        updated = json.loads(real_hooks_cfg.read_text("utf-8"))
        self.assertIn("existing-group", updated)
        hook_cmd = updated["hc-session"]["PreInvocation"][0]["command"]
        # Executing the generated command via sh -c must succeed and output {}.
        cmd_res = subprocess.run(
            ["/bin/sh", "-c", hook_cmd],
            input="",
            text=True,
            capture_output=True,
            env={**env, "HC_TERMINAL_ID": ""},
            check=False,
        )
        self.assertEqual(cmd_res.returncode, 0, cmd_res.stderr)
        self.assertEqual(cmd_res.stdout, "{}\n")

        backups = list(special_root.glob("real-hooks.json.bak.*"))
        self.assertEqual(len(backups), 1)

        # Uninstall dry-run makes no changes.
        subprocess.run(["/bin/sh", str(UNINSTALL_SH), "--dry-run"], env=env, check=True, capture_output=True)
        self.assertTrue((bin_dir / "hc-session").exists())
        self.assertIn("hc-session", json.loads(real_hooks_cfg.read_text("utf-8")))

        # Uninstall twice (idempotent).
        subprocess.run(["/bin/sh", str(UNINSTALL_SH)], env=env, check=True, capture_output=True)
        subprocess.run(["/bin/sh", str(UNINSTALL_SH)], env=env, check=True, capture_output=True)

        self.assertTrue(hooks_cfg_link.is_symlink())
        self.assertEqual(stat.S_IMODE(real_hooks_cfg.stat().st_mode), 0o644)
        self.assertFalse((bin_dir / "hc-session").exists())
        self.assertFalse((hooks_dir / "hc-session-agy.sh").exists())
        self.assertFalse((pi_ext_dir / "hc-session.ts").exists())
        after = json.loads(real_hooks_cfg.read_text("utf-8"))
        self.assertIn("existing-group", after)
        self.assertNotIn("hc-session", after)

    def test_install_and_uninstall_fail_safely_on_corrupt_hooks_json(self) -> None:
        bin_dir = self.root / "bad-bin"
        hooks_dir = self.root / "bad-hooks"
        pi_ext_dir = self.root / "bad-pi"
        hooks_cfg = self.root / "bad-hooks.json"
        hooks_cfg.write_text("{corrupt", encoding="utf-8")

        env = os.environ.copy()
        env.update(
            {
                "HC_SESSION_BIN_DIR": str(bin_dir),
                "HC_SESSION_HOOKS_CONFIG": str(hooks_cfg),
                "HC_SESSION_HOOKS_DIR": str(hooks_dir),
                "HC_SESSION_PI_EXT_DIR": str(pi_ext_dir),
            }
        )

        # Install fails before copying any files (no partial install).
        r_in = subprocess.run(["/bin/sh", str(INSTALL_SH)], env=env, capture_output=True, text=True)
        self.assertNotEqual(r_in.returncode, 0)
        self.assertFalse((bin_dir / "hc-session").exists())
        self.assertFalse((hooks_dir / "hc-session-agy.sh").exists())
        self.assertFalse((pi_ext_dir / "hc-session.ts").exists())

        # Uninstall fails before deleting any existing script files (no dangling hooks).
        hooks_dir.mkdir(parents=True)
        hook_file = hooks_dir / "hc-session-agy.sh"
        hook_file.write_text("#!/bin/sh\n", encoding="utf-8")
        r_un = subprocess.run(["/bin/sh", str(UNINSTALL_SH)], env=env, capture_output=True, text=True)
        self.assertNotEqual(r_un.returncode, 0)
        self.assertTrue(hook_file.exists())

    def test_install_preflight_rejects_readonly_symlink_target_dir(self) -> None:
        ro_dir = self.root / "ro-dir"
        ro_dir.mkdir(parents=True)
        real_hooks = ro_dir / "real-hooks.json"
        real_hooks.write_text("{}", encoding="utf-8")

        hooks_link = self.root / "hooks.json"
        hooks_link.symlink_to(real_hooks)

        bin_dir = self.root / "ro-bin"
        hooks_dir = self.root / "ro-hooks"
        pi_ext_dir = self.root / "ro-pi"

        ro_dir.chmod(0o555)
        try:
            env = os.environ.copy()
            env.update(
                {
                    "HC_SESSION_BIN_DIR": str(bin_dir),
                    "HC_SESSION_HOOKS_CONFIG": str(hooks_link),
                    "HC_SESSION_HOOKS_DIR": str(hooks_dir),
                    "HC_SESSION_PI_EXT_DIR": str(pi_ext_dir),
                }
            )
            res = subprocess.run(["/bin/sh", str(INSTALL_SH)], env=env, capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("[stage:preflight]", res.stdout)
            self.assertNotIn("[stage:execute]", res.stdout)
            self.assertFalse((bin_dir / "hc-session").exists())
            self.assertFalse((hooks_dir / "hc-session-agy.sh").exists())
            self.assertFalse((pi_ext_dir / "hc-session.ts").exists())
        finally:
            ro_dir.chmod(0o755)

    def test_pi_extension_runtime_behavior(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        xdg_state = self.root / "pi-xdg-state"
        script = f"""
import assert from "node:assert/strict";
import fs from "node:fs";
import mod from {json.dumps(PI_EXT.resolve().as_uri())};

const handlers = {{}};
const pi = {{
  on(event, fn) {{
    handlers[event] = fn;
  }},
}};

mod(pi);
assert.equal(typeof handlers.session_start, "function");

// Headless modes must be ignored.
for (const mode of ["print", "json", "rpc"]) {{
  handlers.session_start(
    {{ reason: "startup" }},
    {{ mode, sessionManager: {{ getSessionId: () => "headless-id", getCwd: () => "/tmp" }} }},
  );
}}
// Legacy ctx without mode and hasUI=false must also be ignored.
handlers.session_start(
  {{ reason: "startup" }},
  {{ hasUI: false, sessionManager: {{ getSessionId: () => "legacy-headless", getCwd: () => "/tmp" }} }},
);
assert.equal(fs.readdirSync(process.env.HC_SESSION_CACHE_DIR).length, 0);

// TUI mode writes for startup, new, resume, fork.
for (const [reason, sid] of [["startup", "pi-1"], ["new", "pi-2"], ["resume", "pi-3"], ["fork", "pi-4"]]) {{
  handlers.session_start(
    {{ reason }},
    {{ mode: "tui", sessionManager: {{ getSessionId: () => sid, getCwd: () => "/repo/pi" }} }},
  );
}}
"""
        env = os.environ.copy()
        for k in ("HC_TERMINAL_SOCKET", "HC_SOCKET", "HC_SESSION", "XDG_RUNTIME_DIR"):
            env.pop(k, None)
        env.update(
            {
                "HC_TERMINAL_ID": "t-pi",
                "HC_SESSION_CACHE_DIR": str(self.cache_dir),
                "XDG_STATE_HOME": str(xdg_state),
            }
        )
        res = subprocess.run([node, "--input-type=module", "-e", script], env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

        # Verify default socket hash matches hc_session.py and file mode is 0600.
        expected_sock = str(xdg_state / "herdr-core" / "default" / "default.sock")
        rec_file = expected_record_file(self.cache_dir, expected_sock, "t-pi")
        self.assertTrue(rec_file.is_file())
        self.assertEqual(stat.S_IMODE(rec_file.stat().st_mode), 0o600)
        rec = json.loads(rec_file.read_text("utf-8"))
        self.assertEqual(rec["agent"], "pi")
        self.assertEqual(rec["session_id"], "pi-4")
        self.assertEqual(rec["cwd"], "/repo/pi")

        # Nested child pi must not overwrite live parent record.
        parent_pid = os.getpid()
        rec["pid"] = parent_pid
        rec["session_id"] = "parent-pi"
        rec_file.write_text(json.dumps(rec), encoding="utf-8")
        child_script = f"""
import mod from {json.dumps(PI_EXT.resolve().as_uri())};
const handlers = {{}};
mod({{ on(e, fn) {{ handlers[e] = fn; }} }});
handlers.session_start(
  {{ reason: "startup" }},
  {{ mode: "tui", sessionManager: {{ getSessionId: () => "child-pi", getCwd: () => "/repo/pi" }} }},
);
"""
        subprocess.run([node, "--input-type=module", "-e", child_script], env=env, check=True)
        self.assertEqual(json.loads(rec_file.read_text("utf-8"))["session_id"], "parent-pi")


if __name__ == "__main__":
    unittest.main()
