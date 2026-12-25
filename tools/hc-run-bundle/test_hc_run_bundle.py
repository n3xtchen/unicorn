#!/usr/bin/env python3
"""Unit and integration tests for hc-run-bundle."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hc_run_bundle  # noqa: E402

SCRIPT = Path(__file__).resolve().parent / "hc_run_bundle.py"


def make_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def write_fake_agy_session(
    gemini_dir: Path,
    conversation_id: str,
    title: str,
    workspace: str,
) -> None:
    base = gemini_dir / "antigravity-cli"
    log_dir = base / "brain" / conversation_id / ".system_generated" / "logs"
    ann_dir = base / "annotations"
    log_dir.mkdir(parents=True, exist_ok=True)
    ann_dir.mkdir(parents=True, exist_ok=True)

    (ann_dir / f"{conversation_id}.pbtxt").write_text(
        f'title: "{title}"\n',
        encoding="utf-8",
    )
    events = [
        {
            "step_index": 1,
            "timestamp": "2026-12-24T09:00:00Z",
            "type": "USER_INPUT",
            "content": (
                "<USER_REQUEST>\n实现 hc-run-bundle 案例打包\n</USER_REQUEST>\n"
                "<ADDITIONAL_METADATA>\n"
                "The current local time is: 2026-12-24T17:00:00+08:00.\n"
                f"Active workspace: {workspace}\n"
                "</ADDITIONAL_METADATA>"
            ),
        },
        {
            "step_index": 2,
            "timestamp": "2026-12-24T09:01:00Z",
            "type": "PLANNER_RESPONSE",
            "content": f"已完成设计并写入 {Path.home()}/demo/out.md",
        },
    ]
    (log_dir / "transcript_full.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        encoding="utf-8",
    )


def write_fake_pi_session(
    pi_dir: Path,
    session_id: str,
    cwd: str,
) -> Path:
    resolved = str(Path(cwd).resolve())
    safe = resolved.lstrip("/").replace("/", "-")
    session_dir = pi_dir / "sessions" / f"--{safe}--"
    session_dir.mkdir(parents=True, exist_ok=True)
    out = session_dir / f"2026-12-24T09-00-00Z_{session_id}.jsonl"
    lines = [
        {
            "type": "session",
            "version": 3,
            "id": session_id,
            "timestamp": "2026-12-24T09:00:00Z",
            "cwd": cwd,
        },
        {
            "type": "model_change",
            "id": "e1",
            "parentId": None,
            "timestamp": "2026-12-24T09:00:01Z",
            "provider": "anthropic",
            "modelId": "claude-sonnet-4",
        },
        {
            "type": "thinking_level_change",
            "id": "e2",
            "parentId": "e1",
            "timestamp": "2026-12-24T09:00:02Z",
            "thinkingLevel": "medium",
        },
        {
            "type": "message",
            "id": "e3",
            "parentId": "e2",
            "timestamp": "2026-12-24T09:00:03Z",
            "message": {
                "role": "user",
                "content": f"请检查 {Path.home()}/project/app.py 的改动",
            },
        },
        {
            "type": "message",
            "id": "e4",
            "parentId": "e3",
            "timestamp": "2026-12-24T09:00:04Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "toolCall", "name": "read_file", "arguments": {"path": "app.py"}},
                    {"type": "text", "text": "未发现 P0/P1 阻断项，可以放行。"},
                ],
            },
        },
        {
            "type": "message",
            "id": "e5",
            "parentId": "e4",
            "timestamp": "2026-12-24T09:00:05Z",
            "message": {
                "role": "bashExecution",
                "command": "pytest -q",
            },
        },
        {
            "type": "compaction",
            "id": "e6",
            "parentId": "e5",
            "timestamp": "2026-12-24T09:00:06Z",
            "summary": "评审完成并确认测试通过。",
            "firstKeptEntryId": "e3",
            "tokensBefore": 1200,
        },
    ]
    out.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    return out


class TestHcRunBundle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test-hc-bundle-")
        self.root = Path(self._tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.repo_dir = self.root / "repo"
        self.repo_dir.mkdir()
        self.run_dir = self.repo_dir / ".hc-runs" / "demo-task"
        self.run_dir.mkdir(parents=True)
        self.gemini_dir = self.root / "gemini"
        self.pi_dir = self.root / "pi-agent"

        (self.run_dir / "meta.json").write_text(
            json.dumps(
                {
                    "task_id": "demo-task",
                    "workdir": str(self.repo_dir),
                    "repo_root": str(self.repo_dir),
                }
            ),
            encoding="utf-8",
        )
        (self.run_dir / "task.md").write_text("# Task\n\nDemo goal\n", encoding="utf-8")
        (self.run_dir / "final.md").write_text(
            f"# Final\n\nPath: {Path.home()}/repo/file.py\n",
            encoding="utf-8",
        )

        # Init minimal git repo for --with-diff
        subprocess.run(["git", "init", "-q", str(self.repo_dir)], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "config", "user.email", "test@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "config", "user.name", "Test"],
            check=True,
        )
        (self.repo_dir / "hello.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "hello.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-qm", "init"], check=True)
        (self.repo_dir / "hello.txt").write_text("v2\n", encoding="utf-8")

        self.agy_sid = "11111111-2222-3333-4444-555555555555"
        self.pi_sid = "pi-sess-abc12345"
        write_fake_agy_session(self.gemini_dir, self.agy_sid, "case: demo", str(self.repo_dir))
        write_fake_pi_session(self.pi_dir, self.pi_sid, str(self.repo_dir))

        self.mock_hc = self.bin_dir / "hc"
        self.mock_hc_session = self.bin_dir / "hc-session"
        make_executable(
            self.mock_hc,
            f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if args[:2] == ["ls", "--json"]:
    print(json.dumps([
        {{
            "address": "t10a",
            "name": "coord-demo",
            "cwd": {json.dumps(str(self.repo_dir))},
            "labels": {{"hc.task": "demo-task", "hc.role": "coord", "hc.parent": "t00"}},
        }},
        {{
            "address": "t10b",
            "name": "review-demo",
            "cwd": {json.dumps(str(self.repo_dir))},
            "labels": {{"hc.task": "demo-task", "hc.role": "review", "hc.parent": "t10a"}},
        }},
        {{
            "address": "t10c",
            "name": "nosess-demo",
            "cwd": {json.dumps(str(self.repo_dir))},
            "labels": {{"hc.task": "demo-task", "hc.role": "dev", "hc.parent": "t10a"}},
        }},
        {{
            "address": "t99x",
            "name": "other-task",
            "cwd": {json.dumps(str(self.repo_dir))},
            "labels": {{"hc.task": "other", "hc.role": "dev"}},
        }},
    ]))
elif args[:2] == ["get", "--json"]:
    tid = args[-1]
    print(json.dumps({{
        "address": tid,
        "name": f"term-{{tid}}",
        "cwd": {json.dumps(str(self.repo_dir))},
        "labels": {{"hc.role": "single"}},
    }}))
else:
    sys.exit(1)
""",
        )
        make_executable(
            self.mock_hc_session,
            f"""#!/usr/bin/env python3
import json, sys
tid = sys.argv[2]
records = {{
    "t10a": {{
        "agent": "agy",
        "session_id": {json.dumps(self.agy_sid)},
        "terminal_id": "t10a",
        "pid": 1001,
        "cwd": {json.dumps(str(self.repo_dir))},
        "updated_at": "2026-12-24T09:00:10Z",
    }},
    "t10b": {{
        "agent": "pi",
        "session_id": {json.dumps(self.pi_sid)},
        "terminal_id": "t10b",
        "pid": 1002,
        "cwd": {json.dumps(str(self.repo_dir))},
        "updated_at": "2026-12-24T09:00:11Z",
    }},
    "t10c": {{
        "agent": "pi",
        "session_id": "pi-missing-9999",
        "terminal_id": "t10c",
        "pid": 1003,
        "cwd": {json.dumps(str(self.repo_dir))},
        "updated_at": "2026-12-24T09:00:12Z",
    }},
}}
if tid in records:
    print(json.dumps(records[tid]))
    sys.exit(0)
sys.stderr.write(f"no record for {{tid}}\\n")
sys.exit(1)
""",
        )

        self.env = os.environ.copy()
        self.env["HC_BIN"] = str(self.mock_hc)
        self.env["HC_SESSION_BIN"] = str(self.mock_hc_session)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )

    def test_bind_persists_and_deduplicates(self) -> None:
        r1 = self.run_cli("bind", "--task", "demo-task", "--cwd", str(self.repo_dir), "--json")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        data1 = json.loads(r1.stdout)
        # 3 task terminals + auto-discovered parent t00 (skipped since mock_hc_session has no record for t00)
        self.assertEqual(data1["matched_terminals"], 4)
        self.assertEqual(data1["added"], 3)
        self.assertEqual([s["terminal_id"] for s in data1["skipped"]], ["t00"])

        sessions_file = self.run_dir / "sessions.json"
        self.assertTrue(sessions_file.is_file())
        saved = json.loads(sessions_file.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["sessions"]), 3)

        # Second bind should deduplicate (added=0)
        r2 = self.run_cli("bind", "--task", "demo-task", "--cwd", str(self.repo_dir), "--json")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        data2 = json.loads(r2.stdout)
        self.assertEqual(data2["added"], 0)
        self.assertEqual(len(data2["sessions"]), 3)

        # inspect reads persisted sessions
        ri = self.run_cli("inspect", "--task", "demo-task", "--cwd", str(self.repo_dir), "--json")
        self.assertEqual(ri.returncode, 0, ri.stderr)
        insp = json.loads(ri.stdout)
        self.assertEqual(len(insp["sessions"]), 3)
        self.assertIn("sessions.json", insp["artifacts"])

    def test_pack_full_dir_mixed_agy_and_pi(self) -> None:
        out_dir = self.root / "case-full"
        proc = self.run_cli(
            "pack",
            "--task",
            "demo-task",
            "--cwd",
            str(self.repo_dir),
            "--preset",
            "full",
            "--with-diff",
            "--gemini-dir",
            str(self.gemini_dir),
            "--pi-dir",
            str(self.pi_dir),
            "--out",
            str(out_dir),
            "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(res["sessions_total"], 3)
        self.assertEqual(res["sessions_ok"], 2)

        case_json = json.loads((out_dir / "case.json").read_text(encoding="utf-8"))
        by_role = {s["role"]: s for s in case_json["sessions"]}
        self.assertEqual(by_role["coord"]["status"], "ok")
        self.assertEqual(by_role["review"]["status"], "ok")
        self.assertEqual(by_role["dev"]["status"], "no_session_flag")

        # Artifacts copied
        self.assertTrue((out_dir / "artifacts" / "task.md").is_file())
        self.assertTrue((out_dir / "artifacts" / "sessions.json").is_file())

        # agy session outputs
        agy_dir = out_dir / by_role["coord"]["dir"]
        self.assertTrue((agy_dir / "dialogue.md").is_file())
        self.assertTrue((agy_dir / "full-trace.json").is_file())
        self.assertTrue((agy_dir / "raw").is_dir())

        # pi session outputs
        pi_dir = out_dir / by_role["review"]["dir"]
        pi_md = (pi_dir / "dialogue.md").read_text(encoding="utf-8")
        self.assertIn("Model changed to `anthropic/claude-sonnet-4`", pi_md)
        self.assertIn("Thinking level changed to `medium`", pi_md)
        self.assertIn("`read_file`", pi_md)
        self.assertIn("pytest -q", pi_md)
        self.assertIn("上下文压缩（Compaction）", pi_md)
        self.assertTrue((pi_dir / "full-trace.json").is_file())
        self.assertTrue((pi_dir / "raw").is_dir())

        # git diff snapshot
        self.assertEqual(case_json["code"]["status"], "ok")
        patch = (out_dir / "code" / "changes.patch").read_text(encoding="utf-8")
        self.assertIn("+v2", patch)

    def test_pack_showcase_zip_redacts_home_and_omits_raw(self) -> None:
        zip_path = self.root / "case-showcase.zip"
        proc = self.run_cli(
            "pack",
            "--task",
            "demo-task",
            "--cwd",
            str(self.repo_dir),
            "--preset",
            "showcase",
            "--gemini-dir",
            str(self.gemini_dir),
            "--pi-dir",
            str(self.pi_dir),
            "--out",
            str(zip_path),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(zip_path.is_file())

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            self.assertIn("case.json", names)
            case_manifest = json.loads(zf.read("case.json").decode("utf-8"))
            self.assertEqual(
                sum(1 for s in case_manifest["sessions"] if s["status"] == "ok"),
                2,
            )
            self.assertIn("code/changes.patch", names)
            self.assertFalse(any("/raw/" in n for n in names))
            self.assertFalse(any(n.endswith("full-trace.json") for n in names))

            final_md = zf.read("artifacts/final.md").decode("utf-8")
            self.assertNotIn(str(Path.home()), final_md)
            self.assertIn("~/repo/file.py", final_md)

            pi_dialogue_name = next(n for n in names if n.startswith("sessions/review__") and n.endswith("dialogue.md"))
            pi_dialogue = zf.read(pi_dialogue_name).decode("utf-8")
            self.assertNotIn(str(Path.home()), pi_dialogue)
            self.assertIn("~/project/app.py", pi_dialogue)

    def test_pack_single_terminal_and_no_live_bind(self) -> None:
        # First bind persists to sessions.json, then pack with --no-live-bind works even if hc-session fails
        out_dir = self.root / "single"
        proc = self.run_cli(
            "pack",
            "--terminal",
            "t10b",
            "--preset",
            "review",
            "--pi-dir",
            str(self.pi_dir),
            "--out",
            str(out_dir),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((out_dir / "case.json").is_file())
        self.assertTrue(any((out_dir / "sessions").glob("single__t10b__*/dialogue.md")))

        # Dry-run should not create output file
        dry_zip = self.root / "should-not-exist.zip"
        dry = self.run_cli(
            "pack",
            "--task",
            "demo-task",
            "--cwd",
            str(self.repo_dir),
            "--dry-run",
            "--out",
            str(dry_zip),
            "--json",
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse(dry_zip.exists())
        dry_payload = json.loads(dry.stdout)
        self.assertTrue(dry_payload["dry_run"])
        self.assertTrue(dry_payload["live_probe"])

        dry_noprobes = self.run_cli(
            "pack",
            "--task",
            "demo-task",
            "--cwd",
            str(self.repo_dir),
            "--dry-run",
            "--no-live-bind",
            "--out",
            str(dry_zip),
            "--json",
        )
        self.assertEqual(dry_noprobes.returncode, 0, dry_noprobes.stderr)
        self.assertFalse(json.loads(dry_noprobes.stdout)["live_probe"])

    def test_auto_includes_parent_session_and_supports_no_parent(self) -> None:
        parent_sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        write_fake_agy_session(self.gemini_dir, parent_sid, "caller: l0", str(self.repo_dir))

        # meta.json specifies parent_id=t00 (L0 caller without hc.task/hc.role labels)
        (self.run_dir / "meta.json").write_text(
            json.dumps(
                {
                    "task_id": "demo-task",
                    "parent_id": "t00",
                    "workdir": str(self.repo_dir),
                    "repo_root": str(self.repo_dir),
                }
            ),
            encoding="utf-8",
        )

        # Override mock hc & hc-session so t00 is a live unlabeled parent with an agy session
        make_executable(
            self.mock_hc,
            f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if args[:2] == ["ls", "--json"]:
    print(json.dumps([
        {{
            "address": "t10a",
            "name": "coord-demo",
            "cwd": {json.dumps(str(self.repo_dir))},
            "labels": {{"hc.task": "demo-task", "hc.role": "coord", "hc.parent": "t00"}},
        }},
        {{
            "address": "t10b",
            "name": "review-demo",
            "cwd": {json.dumps(str(self.repo_dir))},
            "labels": {{"hc.task": "demo-task", "hc.role": "review", "hc.parent": "t10a"}},
        }},
    ]))
elif args[:2] == ["get", "--json"]:
    tid = args[-1]
    labels = {{}} if tid == "t00" else {{"hc.role": "single"}}
    print(json.dumps({{
        "address": tid,
        "name": "" if tid == "t00" else f"term-{{tid}}",
        "cwd": {json.dumps(str(self.repo_dir))},
        "labels": labels,
    }}))
else:
    sys.exit(1)
""",
        )
        make_executable(
            self.mock_hc_session,
            f"""#!/usr/bin/env python3
import json, sys
tid = sys.argv[2]
records = {{
    "t00": {{
        "agent": "agy",
        "session_id": {json.dumps(parent_sid)},
        "terminal_id": "t00",
        "pid": 1000,
        "cwd": {json.dumps(str(self.repo_dir))},
        "updated_at": "2026-12-24T09:00:05Z",
    }},
    "t10a": {{
        "agent": "agy",
        "session_id": {json.dumps(self.agy_sid)},
        "terminal_id": "t10a",
        "pid": 1001,
        "cwd": {json.dumps(str(self.repo_dir))},
        "updated_at": "2026-12-24T09:00:10Z",
    }},
    "t10b": {{
        "agent": "pi",
        "session_id": {json.dumps(self.pi_sid)},
        "terminal_id": "t10b",
        "pid": 1002,
        "cwd": {json.dumps(str(self.repo_dir))},
        "updated_at": "2026-12-24T09:00:11Z",
    }},
}}
if tid in records:
    print(json.dumps(records[tid]))
    sys.exit(0)
sys.exit(1)
""",
        )

        # 1. --no-parent excludes t00
        r_no_parent = self.run_cli(
            "bind", "--task", "demo-task", "--cwd", str(self.repo_dir), "--no-parent", "--dry-run", "--json"
        )
        self.assertEqual(r_no_parent.returncode, 0, r_no_parent.stderr)
        no_parent_data = json.loads(r_no_parent.stdout)
        self.assertEqual(no_parent_data["matched_terminals"], 2)
        self.assertNotIn("t00", [s["terminal_id"] for s in no_parent_data["sessions"]])

        # 2. Default pack includes t00 as role=parent and exports its dialogue.md
        out_dir = self.root / "with-parent"
        r_pack = self.run_cli(
            "pack",
            "--task",
            "demo-task",
            "--cwd",
            str(self.repo_dir),
            "--preset",
            "review",
            "--gemini-dir",
            str(self.gemini_dir),
            "--pi-dir",
            str(self.pi_dir),
            "--out",
            str(out_dir),
            "--json",
        )
        self.assertEqual(r_pack.returncode, 0, r_pack.stderr)
        res = json.loads(r_pack.stdout)
        self.assertEqual(res["sessions_total"], 3)
        self.assertEqual(res["sessions_ok"], 3)
        by_tid = {s["terminal_id"]: s for s in res["sessions"]}
        self.assertIn("t00", by_tid)
        self.assertEqual(by_tid["t00"]["role"], "parent")
        self.assertTrue(by_tid["t00"]["dir"].startswith("sessions/parent__t00__aaaaaaaa"))
        self.assertTrue((out_dir / by_tid["t00"]["dir"] / "dialogue.md").is_file())

    def test_ignores_placeholder_parent_id(self) -> None:
        (self.run_dir / "meta.json").write_text(
            json.dumps({"task_id": "demo-task", "parent_id": "<L0_TERMINAL_ID>"}),
            encoding="utf-8",
        )
        with mock.patch.object(hc_run_bundle, "query_hc_ls", return_value=[]):
            with mock.patch.object(hc_run_bundle, "query_hc_get", return_value=None) as mock_get:
                targets = hc_run_bundle.discover_task_terminals(
                    "demo-task", [], run_dir=self.run_dir, include_parent=True
                )
        self.assertEqual(targets, [])
        mock_get.assert_not_called()

    def test_skips_missing_parent_terminal(self) -> None:
        (self.run_dir / "meta.json").write_text(
            json.dumps({"task_id": "demo-task", "parent_id": "t_gone"}),
            encoding="utf-8",
        )
        with mock.patch.object(hc_run_bundle, "query_hc_ls", return_value=[]):
            with mock.patch.object(hc_run_bundle, "query_hc_get", return_value=None) as mock_get:
                targets = hc_run_bundle.discover_task_terminals(
                    "demo-task", [], run_dir=self.run_dir, include_parent=True
                )
        self.assertEqual(targets, [])
        mock_get.assert_called_once_with("t_gone")

    def test_explicit_terminal_with_run_dir_does_not_auto_include_parent(self) -> None:
        (self.run_dir / "meta.json").write_text(
            json.dumps({"task_id": "demo-task", "parent_id": "t00"}),
            encoding="utf-8",
        )
        with mock.patch.object(
            hc_run_bundle,
            "query_hc_get",
            side_effect=lambda tid: {"address": tid, "labels": {}},
        ) as mock_get:
            targets = hc_run_bundle.discover_task_terminals(
                None, ["t10b"], run_dir=self.run_dir, include_parent=True
            )
        self.assertEqual([t["address"] for t in targets], ["t10b"])
        mock_get.assert_called_once_with("t10b")


class AtomicOutputTests(unittest.TestCase):
    def test_write_zip_from_dir_preserves_existing_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            src.mkdir()
            (src / "a.txt").write_text("hello", encoding="utf-8")

            zip_path = root / "bundle.zip"
            zip_path.write_bytes(b"ORIGINAL_ZIP")

            with mock.patch.object(zipfile.ZipFile, "write", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    hc_run_bundle.write_zip_from_dir(src, zip_path)

            self.assertEqual(zip_path.read_bytes(), b"ORIGINAL_ZIP")
            leftovers = [p.name for p in root.iterdir() if ".tmp." in p.name]
            self.assertEqual(leftovers, [])

    def test_write_dir_from_dir_atomic_overwrite_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            src.mkdir()
            (src / "new.txt").write_text("new-content", encoding="utf-8")

            out_dir = root / "out"
            out_dir.mkdir()
            (out_dir / "sentinel.txt").write_text("keep-me", encoding="utf-8")

            # Failure during copytree leaves original directory untouched
            with mock.patch.object(shutil, "copytree", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    hc_run_bundle.write_dir_from_dir(src, out_dir)
            self.assertEqual((out_dir / "sentinel.txt").read_text(encoding="utf-8"), "keep-me")
            self.assertEqual([p.name for p in root.iterdir() if ".tmp." in p.name or ".bak." in p.name], [])

            # Failure during second os.replace rolls back backup to out_dir
            real_replace = os.replace
            calls = {"count": 0}

            def flaky_replace(a: os.PathLike[str] | str, b: os.PathLike[str] | str) -> None:
                calls["count"] += 1
                if calls["count"] == 2:
                    raise OSError("rename failed")
                real_replace(a, b)

            with mock.patch.object(hc_run_bundle.os, "replace", side_effect=flaky_replace):
                with self.assertRaises(OSError):
                    hc_run_bundle.write_dir_from_dir(src, out_dir)
            self.assertEqual((out_dir / "sentinel.txt").read_text(encoding="utf-8"), "keep-me")
            self.assertEqual([p.name for p in root.iterdir() if ".tmp." in p.name], [])

            # Success replaces directory cleanly and removes backup
            hc_run_bundle.write_dir_from_dir(src, out_dir)
            self.assertFalse((out_dir / "sentinel.txt").exists())
            self.assertEqual((out_dir / "new.txt").read_text(encoding="utf-8"), "new-content")
            self.assertEqual([p.name for p in root.iterdir() if ".tmp." in p.name or ".bak." in p.name], [])


if __name__ == "__main__":
    unittest.main()
