#!/usr/bin/env python3
"""agy_extract.py 单元测试（使用隔离临时目录，不依赖本机真实会话）。"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import agy_extract as mod


def _create_mock_db(db_path: Path, rows: list[tuple], fts_rows: list[tuple] | None = None) -> None:
    con = sqlite3.connect(db_path)
    con.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT "",
            preview TEXT NOT NULL DEFAULT "",
            step_count INTEGER NOT NULL DEFAULT 0,
            last_modified_time TEXT NOT NULL,
            workspace_uris TEXT NOT NULL DEFAULT "",
            status TEXT NOT NULL DEFAULT "",
            source TEXT NOT NULL DEFAULT "",
            project_id TEXT NOT NULL DEFAULT "",
            agent_name TEXT NOT NULL DEFAULT "",
            parent_conversation_id TEXT NOT NULL DEFAULT "",
            nesting_depth INTEGER NOT NULL DEFAULT 0,
            last_user_input_time TEXT NOT NULL DEFAULT "0001-01-01 00:00:00+00:00",
            app_data_dir TEXT NOT NULL DEFAULT "",
            group_id TEXT NOT NULL DEFAULT ""
        )
        """
    )
    con.executemany(
        """
        INSERT INTO conversation_summaries
        (conversation_id, title, preview, step_count, last_modified_time, workspace_uris, app_data_dir)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    if fts_rows is not None:
        con.execute(
            """
            CREATE TABLE conversations_fts (
                conversation_id TEXT,
                chunk_index INTEGER,
                user_step_byte_offsets BLOB,
                agent_step_byte_offsets BLOB,
                user_body TEXT,
                agent_body TEXT
            )
            """
        )
        con.executemany(
            """
            INSERT INTO conversations_fts
            (conversation_id, chunk_index, user_step_byte_offsets, agent_step_byte_offsets, user_body, agent_body)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            fts_rows,
        )
    con.commit()
    con.close()


class TestAgyExtract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.gemini = Path(self.tmp.name)

        cli_dir = self.gemini / "antigravity-cli"
        app_dir = self.gemini / "antigravity"
        (cli_dir / "annotations").mkdir(parents=True)
        (cli_dir / "brain" / "11111111-aaaa-bbbb-cccc-000000000001" / ".system_generated" / "logs").mkdir(
            parents=True
        )
        (app_dir / "brain" / "22222222-aaaa-bbbb-cccc-000000000002" / ".system_generated" / "logs").mkdir(
            parents=True
        )

        # CLI DB: 包含前导空格标题、交叉 app_data_dir、无 transcript 仅 FTS 会话
        _create_mock_db(
            cli_dir / "conversation_summaries.db",
            rows=[
                (
                    "11111111-aaaa-bbbb-cccc-000000000001",
                    " demo:权重重构",
                    "重构权重模块",
                    10,
                    "2026-11-20 10:00:00+00:00",
                    '["file:///Users/alice/work/repo"]',
                    "antigravity-cli",
                ),
                (
                    "22222222-aaaa-bbbb-cccc-000000000002",
                    "demo:评审修复",
                    "修复问题",
                    6,
                    "2026-11-20 11:00:00+00:00",
                    '["file:///Users/alice/work/repo"]',
                    "antigravity",
                ),
                (
                    "33333333-aaaa-bbbb-cccc-000000000003",
                    "demo:历史FTS",
                    "历史记录",
                    4,
                    "2026-11-19 08:00:00+00:00",
                    "",
                    "antigravity-cli",
                ),
                (
                    "44444444-aaaa-bbbb-cccc-000000000004",
                    "",
                    "pbtxt 补标题",
                    2,
                    "2026-11-18 08:00:00+00:00",
                    "",
                    "antigravity-cli",
                ),
            ],
            fts_rows=[
                (
                    "33333333-aaaa-bbbb-cccc-000000000003",
                    0,
                    b"[[0,0],[2,10]]",
                    b"[[1,0]]",
                    "第一问\n第二问\n",
                    "第一答\n",
                )
            ],
        )

        # App DB: 同一 ID 但 title 为空，验证合并时不会被空 title 覆盖
        _create_mock_db(
            app_dir / "conversation_summaries.db",
            rows=[
                (
                    "22222222-aaaa-bbbb-cccc-000000000002",
                    "",
                    "修复问题",
                    6,
                    "2026-11-20 11:00:00+00:00",
                    '["file:///Users/alice/work/repo"]',
                    "antigravity",
                )
            ],
        )

        # pbtxt 八进制 UTF-8 标题："other:中文标题"，同时覆盖 DB 中的自动标题
        encoded = "".join(f"\\{b:03o}" for b in "中文标题".encode("utf-8"))
        (cli_dir / "annotations" / "44444444-aaaa-bbbb-cccc-000000000004.pbtxt").write_text(
            f'title:"other:{encoded}"\n', encoding="utf-8"
        )
        # 给会话 2 写入手动命名 annotation，验证它优先于 DB 中的 title
        (cli_dir / "annotations" / "22222222-aaaa-bbbb-cccc-000000000002.pbtxt").write_text(
            'title:"demo:手动重命名覆盖DB"\n', encoding="utf-8"
        )

        # 写入会话 1 的 transcript_full.jsonl（含围栏代码、设置变更、工具调用、压缩、报错）
        tr1 = (
            cli_dir
            / "brain"
            / "11111111-aaaa-bbbb-cccc-000000000001"
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        steps1 = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-20T09:00:00Z",
                "content": (
                    "<USER_REQUEST>\n请帮我重构权重脚本\n```python\nprint(1)\n```\n</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-20T17:00:00+08:00.\n</ADDITIONAL_METADATA>\n"
                    "<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection` to Gemini.\n</USER_SETTINGS_CHANGE>"
                ),
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-20T09:00:05Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 1000,
                "cache_read_tokens": 3000,
                "output_tokens": 200,
                "thinking": "Inspect script first.",
                "tool_calls": [{"name": "read_file", "args": {"Path": '"/tmp/a.py"'}}],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-11-20T09:00:06Z",
                "content": "print('hello')",
            },
            {
                "step_index": 3,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "created_at": "2026-11-20T09:00:10Z",
                "content": "# Resuming from a compaction",
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "ERROR_MESSAGE",
                "status": "ERROR",
                "created_at": "2026-11-20T09:00:11Z",
                "error": "timeout error",
            },
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-20T09:00:20Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 500,
                "cache_read_tokens": 3500,
                "output_tokens": 150,
                "content": "已完成重构，详见变更。",
            },
            {
                "step_index": 6,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-20T09:05:20Z",
                "content": "<USER_REQUEST>\n再补一下单元测试\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n</ADDITIONAL_METADATA>",
            },
            {
                "step_index": 7,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-20T09:05:30Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 400,
                "cache_read_tokens": 4000,
                "output_tokens": 100,
                "content": "单元测试已补充并通过。",
            },
        ]
        tr1.write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in steps1) + "\n", encoding="utf-8")

        # 写入会话 2（在 antigravity 目录下）
        tr2 = (
            app_dir
            / "brain"
            / "22222222-aaaa-bbbb-cccc-000000000002"
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        steps2 = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-20T10:50:00Z",
                "content": "<USER_REQUEST>\n修复 P0 问题\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-20T10:50:10Z",
                "content": "P0 问题已修复。",
            },
        ]
        tr2.write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in steps2) + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_load_merge_and_pbtxt_decode(self) -> None:
        sessions = mod.load_sessions(self.gemini, source="all")
        self.assertEqual(len(sessions), 4)
        self.assertEqual(sessions["11111111-aaaa-bbbb-cccc-000000000001"].clean_title, "demo:权重重构")
        self.assertEqual(sessions["22222222-aaaa-bbbb-cccc-000000000002"].clean_title, "demo:手动重命名覆盖DB")
        self.assertTrue(sessions["22222222-aaaa-bbbb-cccc-000000000002"].is_manual_named)
        self.assertEqual(sessions["22222222-aaaa-bbbb-cccc-000000000002"].db_title, "demo:评审修复")
        self.assertEqual(sessions["22222222-aaaa-bbbb-cccc-000000000002"].transcript_kind, "compact")
        self.assertEqual(sessions["33333333-aaaa-bbbb-cccc-000000000003"].transcript_kind, "fts")
        self.assertEqual(sessions["44444444-aaaa-bbbb-cccc-000000000004"].clean_title, "other:中文标题")

    def test_detect_prefix_priority(self) -> None:
        self.assertEqual(mod.detect_prefix("model-emsembling:权重重构"), "model-emsembling:")
        self.assertEqual(mod.detect_prefix(" model-emsembling:权重-生产验证"), "model-emsembling:")
        self.assertEqual(mod.detect_prefix("转正述职2026-自评生成"), "转正述职2026-")
        self.assertEqual(mod.detect_prefix("Organizing Non-Git Directory"), "(no-prefix)")

    def test_prefix_filter_ignores_leading_space(self) -> None:
        sessions = mod.load_sessions(self.gemini, source="all")
        matched = mod.filter_sessions(sessions, prefixes=["demo:"], ascending=True)
        self.assertEqual(
            [m.conversation_id[:8] for m in matched],
            ["33333333", "11111111", "22222222"],
        )
        strict = mod.filter_sessions(sessions, prefixes=["demo:"], strict_whitespace=True)
        self.assertNotIn("11111111", [m.conversation_id[:8] for m in strict])

    def test_parse_full_transcript_and_fts_fallback(self) -> None:
        sessions = mod.load_sessions(self.gemini, source="all")
        parsed1 = mod.parse_session(sessions["11111111-aaaa-bbbb-cccc-000000000001"])
        self.assertEqual(parsed1["stats"]["user_turns"], 2)
        self.assertEqual(parsed1["stats"]["checkpoints"], 1)
        self.assertEqual(parsed1["stats"]["errors"], 1)
        self.assertEqual(parsed1["stats"]["tool_calls_total"], 1)
        self.assertIn("print(1)", parsed1["turns"][0]["prompt"])
        self.assertEqual(len(parsed1["turns"][0]["settings_changes"]), 1)
        self.assertEqual(parsed1["turns"][1]["gap_from_prev_sec"], 320.0)

        parsed3 = mod.parse_session(sessions["33333333-aaaa-bbbb-cccc-000000000003"])
        self.assertEqual(parsed3["transcript_source"], "fts_fallback")
        self.assertEqual(parsed3["stats"]["user_turns"], 2)
        self.assertEqual(parsed3["turns"][0]["prompt"], "第一问")
        self.assertEqual(parsed3["turns"][0]["assistant_messages"][0]["text"], "第一答")
        self.assertEqual(parsed3["turns"][1]["prompt"], "第二问")

    def test_safe_fence_and_bundle_export_dir(self) -> None:
        out_dir = Path(self.tmp.name) / "exported"
        rc = mod.main(
            [
                "--gemini-dir",
                str(self.gemini),
                "extract",
                "--prefix",
                "demo:",
                "--view",
                "full",
                "--include-thinking",
                "--out-dir",
                str(out_dir),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertTrue((out_dir / "index.md").is_file())
        md_files = sorted(p for p in out_dir.glob("*.md") if p.name != "index.md")
        self.assertEqual(len(md_files), 3)
        content_1 = [p for p in md_files if "11111111" in p.name][0].read_text(encoding="utf-8")
        # 正文含 ```python，外层应自动升格为 ````text
        self.assertIn("````text\n请帮我重构权重脚本", content_1)
        self.assertIn("Inspect script first.", content_1)
        self.assertIn("read_file", content_1)

    def test_bundle_single_file_prompts_preview(self) -> None:
        out_file = Path(self.tmp.name) / "bundle.md"
        rc = mod.main(
            [
                "--gemini-dir",
                str(self.gemini),
                "extract",
                "--prefix",
                "demo:",
                "--view",
                "prompts",
                "--reply-preview",
                "50",
                "--out",
                str(out_file),
            ]
        )
        self.assertEqual(rc, 0)
        text = out_file.read_text(encoding="utf-8")
        self.assertIn("# Antigravity 会话提取汇总", text)
        self.assertIn("已完成重构，详见变更。", text)

    def test_cli_asc_desc_flags(self) -> None:
        parser = mod.build_parser()
        args_list_default = parser.parse_args(["list"])
        self.assertFalse(args_list_default.ascending)
        args_list_asc = parser.parse_args(["list", "--asc"])
        self.assertTrue(args_list_asc.ascending)
        args_ext_default = parser.parse_args(["extract"])
        self.assertTrue(args_ext_default.ascending)
        args_ext_desc = parser.parse_args(["extract", "--desc"])
        self.assertFalse(args_ext_desc.ascending)

    def test_project_dir_and_precise_time_filters(self) -> None:
        from datetime import datetime, timezone

        sessions = mod.load_sessions(self.gemini, source="all")

        # --project 精确匹配末级目录名
        by_proj = mod.filter_sessions(sessions, project="repo", ascending=True)
        self.assertEqual([m.conversation_id[:8] for m in by_proj], ["11111111", "22222222"])
        self.assertEqual(mod.filter_sessions(sessions, project="rep"), [])

        # --dir 匹配精确目录及父目录
        by_dir_exact = mod.filter_sessions(sessions, directory="/Users/alice/work/repo", ascending=True)
        self.assertEqual([m.conversation_id[:8] for m in by_dir_exact], ["11111111", "22222222"])
        by_dir_parent = mod.filter_sessions(sessions, directory="/Users/alice/work", ascending=True)
        self.assertEqual([m.conversation_id[:8] for m in by_dir_parent], ["11111111", "22222222"])
        self.assertEqual(mod.filter_sessions(sessions, directory="/Users/alice/other"), [])

        # --since/--until 支持 ISO-8601，--last 支持相对时间窗口
        by_iso = mod.filter_sessions(
            sessions,
            since="2026-11-20T10:30:00Z",
            until="2026-11-20T11:30:00Z",
        )
        self.assertEqual([m.conversation_id[:8] for m in by_iso], ["22222222"])

        ref_now = datetime(2026, 11, 20, 11, 30, 0, tzinfo=timezone.utc)
        by_last = mod.filter_sessions(sessions, last="1h", now=ref_now)
        self.assertEqual([m.conversation_id[:8] for m in by_last], ["22222222"])
        by_last_2h = mod.filter_sessions(sessions, last="2h", now=ref_now, ascending=True)
        self.assertEqual([m.conversation_id[:8] for m in by_last_2h], ["11111111", "22222222"])

        # 本地 YYYY-MM-DD HH:MM 边界解析
        local_tz = datetime.now().astimezone().tzinfo
        start_local = datetime(2026, 11, 20, 10, 30, tzinfo=timezone.utc).astimezone(local_tz).strftime("%Y-%m-%d %H:%M")
        end_local = datetime(2026, 11, 20, 11, 30, tzinfo=timezone.utc).astimezone(local_tz).strftime("%Y-%m-%d %H:%M")
        by_local_min = mod.filter_sessions(sessions, since=start_local, until=end_local)
        self.assertEqual([m.conversation_id[:8] for m in by_local_min], ["22222222"])

        # 非法/零值 --last 抛出 ValueError
        with self.assertRaises(ValueError):
            mod.filter_sessions(sessions, last="0h", now=ref_now)
        with self.assertRaises(ValueError):
            mod.filter_sessions(sessions, last="abc", now=ref_now)

    def test_bundle_presets_zip_and_dry_run(self) -> None:
        import zipfile

        # 1. --dry-run 不写盘
        dry_out = Path(self.tmp.name) / "should-not-exist"
        rc = mod.main(
            [
                "--gemini-dir",
                str(self.gemini),
                "bundle",
                "--project",
                "repo",
                "--dry-run",
                "--out",
                str(dry_out),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertFalse(dry_out.exists())

        # 2. --preset review 只含 dialogue 与 sessions-index.json
        rev_dir = Path(self.tmp.name) / "bundle-review"
        rc = mod.main(
            [
                "--gemini-dir",
                str(self.gemini),
                "bundle",
                "--id",
                "11111111",
                "--preset",
                "review",
                "--out",
                str(rev_dir),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertTrue((rev_dir / "sessions-index.json").is_file())
        self.assertTrue((rev_dir / "dialogue" / "index.md").is_file())
        self.assertFalse((rev_dir / "full-trace.json").exists())
        self.assertFalse((rev_dir / "raw").exists())

        # 3. --preset raw 只含 sessions-index.json 与 raw/
        raw_dir = Path(self.tmp.name) / "bundle-raw"
        rc = mod.main(
            [
                "--gemini-dir",
                str(self.gemini),
                "bundle",
                "--id",
                "11111111",
                "--preset",
                "raw",
                "--out",
                str(raw_dir),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertTrue((raw_dir / "sessions-index.json").is_file())
        self.assertTrue((raw_dir / "raw" / "11111111-aaaa-bbbb-cccc-000000000001" / "transcript_full.jsonl").is_file())
        self.assertFalse((raw_dir / "dialogue").exists())
        self.assertFalse((raw_dir / "full-trace.json").exists())

        # 4. --preset full + .zip 打包（按目录 + 时间窗过滤）
        zip_out = Path(self.tmp.name) / "case-full.zip"
        rc = mod.main(
            [
                "--gemini-dir",
                str(self.gemini),
                "bundle",
                "--dir",
                "/Users/alice/work/repo",
                "--since",
                "2026-11-20T10:30:00Z",
                "--preset",
                "full",
                "--out",
                str(zip_out),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertTrue(zip_out.is_file())
        with zipfile.ZipFile(zip_out, "r") as zf:
            names = set(zf.namelist())
        self.assertIn("case-full/sessions-index.json", names)
        self.assertIn("case-full/dialogue/index.md", names)
        self.assertIn("case-full/full-trace.json", names)
        self.assertIn(
            "case-full/raw/22222222-aaaa-bbbb-cccc-000000000002/transcript.jsonl",
            names,
        )
        self.assertIn(
            "case-full/raw/22222222-aaaa-bbbb-cccc-000000000002/22222222-aaaa-bbbb-cccc-000000000002.pbtxt",
            names,
        )
        self.assertNotIn(
            "case-full/raw/11111111-aaaa-bbbb-cccc-000000000001/transcript_full.jsonl",
            names,
        )

    def test_list_format_ids(self) -> None:
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = mod.main(
                [
                    "--gemini-dir",
                    str(self.gemini),
                    "list",
                    "--project",
                    "repo",
                    "--asc",
                    "--format",
                    "ids",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            buf.getvalue().strip().splitlines(),
            [
                "11111111-aaaa-bbbb-cccc-000000000001",
                "22222222-aaaa-bbbb-cccc-000000000002",
            ],
        )


if __name__ == "__main__":
    unittest.main()
