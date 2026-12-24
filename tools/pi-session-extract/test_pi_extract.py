#!/usr/bin/env python3
"""pi_extract.py 单元测试（使用隔离临时目录，不依赖本机真实会话）。"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import pi_extract as mod


def _write_session_file(
    pi_dir: Path,
    session_id: str,
    cwd: str,
    entries: list[dict],
    started_at: str = "2026-11-20T09:00:00Z",
    filename: str | None = None,
) -> Path:
    resolved = str(Path(cwd).resolve()) if cwd.startswith("/") else cwd
    safe = resolved.lstrip("/").replace("/", "-")
    sdir = pi_dir / "sessions" / f"--{safe}--"
    sdir.mkdir(parents=True, exist_ok=True)
    out = sdir / (filename or f"2026-11-20T09-00-00Z_{session_id}.jsonl")
    header = {
        "type": "session",
        "version": 3,
        "id": session_id,
        "timestamp": started_at,
        "cwd": cwd,
    }
    lines = [header, *entries]
    out.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    return out


class TestPiExtract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.pi_dir = Path(self.tmp.name)

        self.s1_id = "11111111-aaaa-bbbb-cccc-000000000001"
        self.s2_id = "22222222-aaaa-bbbb-cccc-000000000002"

        _write_session_file(
            self.pi_dir,
            self.s1_id,
            "/Users/alice/work/repo",
            started_at="2026-11-20T09:00:00Z",
            entries=[
                {
                    "type": "session_info",
                    "id": "i1",
                    "timestamp": "2026-11-20T09:00:01Z",
                    "name": "demo:权重重构",
                },
                {
                    "type": "model_change",
                    "id": "m1",
                    "timestamp": "2026-11-20T09:00:02Z",
                    "provider": "anthropic",
                    "modelId": "claude-sonnet-4",
                },
                {
                    "type": "thinking_level_change",
                    "id": "t1",
                    "timestamp": "2026-11-20T09:00:03Z",
                    "thinkingLevel": "medium",
                },
                {
                    "type": "message",
                    "id": "u1",
                    "timestamp": "2026-11-20T09:00:10Z",
                    "message": {
                        "role": "user",
                        "content": f"请帮我重构权重脚本\n```python\nprint(1)\n```\n路径 {Path.home()}/a.py",
                    },
                },
                {
                    "type": "message",
                    "id": "a1",
                    "timestamp": "2026-11-20T09:00:15Z",
                    "message": {
                        "role": "assistant",
                        "provider": "anthropic",
                        "model": "claude-sonnet-4",
                        "usage": {"input": 1000, "cacheRead": 3000, "output": 200},
                        "content": [
                            {"type": "thinking", "thinking": "Inspect script first."},
                            {"type": "toolCall", "id": "tc1", "name": "read_file", "arguments": {"path": "/tmp/a.py"}},
                        ],
                    },
                },
                {
                    "type": "message",
                    "id": "tr1",
                    "timestamp": "2026-11-20T09:00:16Z",
                    "message": {
                        "role": "toolResult",
                        "toolCallId": "tc1",
                        "toolName": "read_file",
                        "isError": False,
                        "content": [{"type": "text", "text": "print('hello')"}],
                    },
                },
                {
                    "type": "message",
                    "id": "bx1",
                    "timestamp": "2026-11-20T09:00:17Z",
                    "message": {
                        "role": "bashExecution",
                        "command": "pytest -q",
                        "output": "1 passed",
                        "exitCode": 0,
                    },
                },
                {
                    "type": "compaction",
                    "id": "cp1",
                    "timestamp": "2026-11-20T09:00:18Z",
                    "summary": "已完成初轮重构。",
                    "tokensBefore": 4200,
                },
                {
                    "type": "message",
                    "id": "a2",
                    "timestamp": "2026-11-20T09:00:20Z",
                    "message": {
                        "role": "assistant",
                        "provider": "anthropic",
                        "model": "claude-sonnet-4",
                        "usage": {"input": 500, "cacheRead": 3500, "output": 150},
                        "content": [{"type": "text", "text": "已完成重构，详见变更。"}],
                    },
                },
                {
                    "type": "message",
                    "id": "u2",
                    "timestamp": "2026-11-20T09:05:30Z",
                    "message": {"role": "user", "content": "再补一下单元测试"},
                },
                {
                    "type": "message",
                    "id": "a3",
                    "timestamp": "2026-11-20T09:05:40Z",
                    "message": {
                        "role": "assistant",
                        "stopReason": "error",
                        "errorMessage": "timeout error",
                        "content": [],
                    },
                },
            ],
        )

        _write_session_file(
            self.pi_dir,
            self.s2_id,
            "/Users/alice/work/other",
            started_at="2026-11-20T10:50:00Z",
            entries=[
                {
                    "type": "message",
                    "id": "u1",
                    "timestamp": "2026-11-20T10:50:01Z",
                    "message": {"role": "user", "content": "修复 P0 问题"},
                },
                {
                    "type": "message",
                    "id": "a1",
                    "timestamp": "2026-11-20T10:50:10Z",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "P0 问题已修复。"}],
                    },
                },
            ],
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_load_and_metadata(self) -> None:
        sessions = mod.load_sessions(self.pi_dir)
        self.assertEqual(len(sessions), 2)
        s1 = sessions[self.s1_id]
        self.assertTrue(s1.is_named)
        self.assertEqual(s1.clean_title, "demo:权重重构")
        self.assertEqual(s1.models, ["anthropic/claude-sonnet-4"])
        s2 = sessions[self.s2_id]
        self.assertFalse(s2.is_named)
        self.assertEqual(s2.display_title, "修复 P0 问题")

    def test_filters_and_list_ids(self) -> None:
        sessions = mod.load_sessions(self.pi_dir)
        self.assertEqual(
            [m.session_id for m in mod.filter_sessions(sessions, project="repo")],
            [self.s1_id],
        )
        self.assertEqual(
            [m.session_id for m in mod.filter_sessions(sessions, directory="/Users/alice/work", ascending=True)],
            [self.s1_id, self.s2_id],
        )
        self.assertEqual(
            [m.session_id for m in mod.filter_sessions(sessions, prefixes=["demo:"])],
            [self.s1_id],
        )
        self.assertEqual(
            [m.session_id for m in mod.filter_sessions(sessions, named_only=True)],
            [self.s1_id],
        )

        ref_now = datetime(2026, 11, 20, 11, 30, 0, tzinfo=timezone.utc)
        self.assertEqual(
            [m.session_id for m in mod.filter_sessions(sessions, last="1h", now=ref_now)],
            [self.s2_id],
        )
        with self.assertRaises(ValueError):
            mod.filter_sessions(sessions, last="0m", now=ref_now)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = mod.main(["--pi-dir", str(self.pi_dir), "list", "--asc", "--format", "ids"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip().splitlines(), [self.s1_id, self.s2_id])

    def test_parse_and_render_views(self) -> None:
        sessions = mod.load_sessions(self.pi_dir)
        parsed = mod.parse_session(sessions[self.s1_id], redact_home=True)
        self.assertEqual(parsed["stats"]["user_turns"], 2)
        self.assertEqual(parsed["stats"]["tool_calls_total"], 1)
        self.assertEqual(parsed["stats"]["checkpoints"], 1)
        self.assertEqual(parsed["stats"]["errors"], 1)
        self.assertEqual(parsed["stats"]["cache_hit_rate_pct"], 81.2)
        self.assertEqual(parsed["turns"][1]["gap_from_prev_sec"], 320.0)
        self.assertNotIn(str(Path.home()), parsed["turns"][0]["prompt"])
        self.assertIn("~/a.py", parsed["turns"][0]["prompt"])

        md_full = mod.render_session_markdown(parsed, view="full", include_thinking=True)
        self.assertIn("````text\n请帮我重构权重脚本", md_full)
        self.assertIn("Model changed to `anthropic/claude-sonnet-4`", md_full)
        self.assertIn("Thinking level changed to `medium`", md_full)
        self.assertIn("Inspect script first.", md_full)
        self.assertIn("read_file", md_full)
        self.assertIn("pytest -q", md_full)
        self.assertIn("上下文压缩（Compaction）", md_full)
        self.assertIn("timeout error", md_full)

        out_prompts = Path(self.tmp.name) / "prompts.md"
        rc = mod.main(
            [
                "--pi-dir",
                str(self.pi_dir),
                "extract",
                "--id",
                "11111111",
                "--view",
                "prompts",
                "--reply-preview",
                "50",
                "--out",
                str(out_prompts),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertIn("已完成重构，详见变更。", out_prompts.read_text(encoding="utf-8"))

    def test_bundle_presets_zip_and_dry_run(self) -> None:
        dry_out = Path(self.tmp.name) / "nope"
        rc = mod.main(
            ["--pi-dir", str(self.pi_dir), "bundle", "--project", "repo", "--dry-run", "--out", str(dry_out)]
        )
        self.assertEqual(rc, 0)
        self.assertFalse(dry_out.exists())

        rev_dir = Path(self.tmp.name) / "bundle-review"
        rc = mod.main(
            ["--pi-dir", str(self.pi_dir), "bundle", "--id", "11111111", "--preset", "review", "--out", str(rev_dir)]
        )
        self.assertEqual(rc, 0)
        self.assertTrue((rev_dir / "sessions-index.json").is_file())
        self.assertTrue((rev_dir / "dialogue" / "index.md").is_file())
        self.assertFalse((rev_dir / "full-trace.json").exists())
        self.assertFalse((rev_dir / "raw").exists())

        zip_out = Path(self.tmp.name) / "case-full.zip"
        rc = mod.main(
            [
                "--pi-dir",
                str(self.pi_dir),
                "bundle",
                "--id",
                "11111111",
                "--preset",
                "full",
                "--redact-home",
                "--out",
                str(zip_out),
            ]
        )
        self.assertEqual(rc, 0)
        with zipfile.ZipFile(zip_out, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("case-full/sessions-index.json", names)
            self.assertIn("case-full/dialogue/index.md", names)
            self.assertIn("case-full/full-trace.json", names)
            self.assertTrue(any(n.startswith(f"case-full/raw/{self.s1_id}/") and n.endswith(".jsonl") for n in names))
            dialogue_name = next(
                n for n in names if n.startswith("case-full/dialogue/") and n.endswith(".md") and not n.endswith("index.md")
            )
            dialogue_text = zf.read(dialogue_name).decode("utf-8")
            self.assertNotIn(str(Path.home()), dialogue_text)
            self.assertIn("~/a.py", dialogue_text)


if __name__ == "__main__":
    unittest.main()
