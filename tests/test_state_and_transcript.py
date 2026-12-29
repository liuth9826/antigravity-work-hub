"""Self-contained tests for state machine, transcript parser, and cold/warm read-only sync."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workhub.conv_source import sync_conversations_snapshot
from workhub.db import WorkHubDB
from workhub.state_machine import (
    PREFIX_CONFIRM,
    PREFIX_DECISION,
    PREFIX_ERROR,
    classify_conversation,
    compute_drift_score,
    detect_manual_native_edit,
    extract_lexical_tokens,
    format_native_title,
)
from workhub.transcript_parser import parse_steps_arg, parse_transcript_incremental


class TestStateAndTranscript(unittest.TestCase):
    def test_all_substates_and_plan_b_prefixes(self) -> None:
        now = 1_800_000_000.0
        d = classify_conversation({"pending_tool": "ask_question"}, now_ts=now)
        self.assertEqual((d.bucket, d.prefix), ("needs_you", PREFIX_DECISION))
        d = classify_conversation({"pending_tool": "exit_plan_mode", "pending_tool_since": now - 5}, now_ts=now)
        self.assertEqual((d.bucket, d.prefix), ("needs_you", PREFIX_CONFIRM))
        d = classify_conversation({"termination_reason": "ERROR", "last_activity_at": now - 10}, now_ts=now)
        self.assertEqual((d.bucket, d.prefix), ("needs_you", PREFIX_ERROR))
        d = classify_conversation({"is_running": True, "steps_done": 3, "steps_total": 5, "last_hook_at": now - 10}, now_ts=now)
        self.assertEqual((d.bucket, d.prefix), ("in_progress", ""))
        d = classify_conversation({"is_running": True, "last_hook_at": now - 10}, now_ts=now)
        self.assertEqual((d.bucket, d.prefix), ("in_progress", ""))
        d = classify_conversation({
            "last_activity_at": now - 60,
            "last_user_view_at": now - 120,
            "last_assistant_snippet": "下一步你想先看哪一块：① 算法实坑 ② 多副本改造？",
        }, now_ts=now)
        self.assertEqual((d.bucket, d.prefix), ("needs_you", PREFIX_DECISION))
        d = classify_conversation({
            "last_activity_at": now - 60,
            "last_user_view_at": now - 120,
            "last_assistant_snippet": "已完成。\n```python\nval = x if ok else y?\n```",
            "files_edited_in_turn": 1,
        }, now_ts=now)
        self.assertEqual((d.bucket, d.prefix), ("review", ""))
        d = classify_conversation({"termination_reason": "USER_CANCELED", "last_activity_at": now - 90000}, now_ts=now)
        self.assertEqual((d.bucket, d.prefix), ("archivable", ""))
        d = classify_conversation({"last_activity_at": now - 8 * 86400, "last_user_view_at": now - 8 * 86400}, now_ts=now)
        self.assertEqual((d.bucket, d.prefix), ("archivable", ""))

    def test_manual_lock_ignores_initial_auto_title_but_locks_real_edits(self) -> None:
        edited, core = detect_manual_native_edit(
            live_title="Fix Replace Base Race Condition",
            observed_initial_title="Fix Replace Base Race Condition",
            last_synced_full_title="",
            current_core_title="Fix Replace Base Race Condition",
        )
        self.assertFalse(edited)
        edited, core = detect_manual_native_edit(
            live_title="◔ 3/5 · 双端同步压测专项",
            observed_initial_title="Fix Replace Base Race Condition",
            last_synced_full_title="◔ 3/5 · 修复 replace_base 竞态",
            current_core_title="修复 replace_base 竞态",
        )
        self.assertTrue(edited)
        self.assertEqual(core, "双端同步压测专项")
        self.assertEqual(format_native_title(PREFIX_DECISION, core), "◆ 待拍板 · 双端同步压测专项")
        self.assertEqual(format_native_title(PREFIX_ERROR, core), "● 出错 · 双端同步压测专项")
        self.assertEqual(format_native_title("", "◎ 待验收 · 旧标题清理"), "旧标题清理")

    def test_double_encoded_steps_and_truncated_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            tr = d / "transcript.jsonl"
            full = d / "transcript_full.jsonl"
            steps_json = json.dumps([
                {"status": "done", "title": "Step A"},
                {"status": "in_progress", "title": "Step B"},
                {"status": "pending", "title": "Step C"},
            ])
            tr.write_text(
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>修复并发问题</USER_REQUEST>"}) + "\n"
                + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "truncated_fields": ["tool_calls"], "tool_calls": []}) + "\n",
                encoding="utf-8",
            )
            full.write_text(
                json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "update_steps", "args": {"steps": steps_json}}]}) + "\n",
                encoding="utf-8",
            )
            parsed = parse_transcript_incremental(tr)
            sig = parsed["signals"]
            self.assertEqual(sig["first_user_input"], "修复并发问题")
            self.assertEqual((sig["steps_done"], sig["steps_total"]), (1, 3))
            self.assertEqual(sig["current_step_title"], "Step B")

        steps, done, total, cur = parse_steps_arg({"steps": [{"status": "done", "title": "X"}, {"status": "pending", "title": "Y"}]})
        self.assertEqual((done, total, cur), (1, 2, "Y"))

    def test_drift_score(self) -> None:
        base = extract_lexical_tokens("修复 replace_base 并发竞态与锁粒度")
        same = compute_drift_score(base, "继续跑 replace_base 并发单测验证锁")
        diff = compute_drift_score(base, "整理季度汇报提纲与周报模板")
        self.assertLess(same, 0.72)
        self.assertGreaterEqual(diff, 0.72)

    def test_cold_and_warm_readonly_scan_with_synthetic_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            data_dir = base / "data"
            projects_dir = base / "projects"
            annotations_dir = base / "annotations"
            brain_dir = base / "brain"
            cli_brain_dir = base / "cli_brain"
            for p in (projects_dir, annotations_dir, brain_dir, cli_brain_dir):
                p.mkdir(parents=True)

            (projects_dir / "p1.json").write_text(
                json.dumps({"id": "p1", "name": "demo-project"}),
                encoding="utf-8",
            )
            cid = "11111111-2222-3333-4444-555555555555"
            (annotations_dir / f"{cid}.pbtxt").write_text(
                'title:"Initial Auto Title"\narchived:false\nmarked_as_unread:true\n',
                encoding="utf-8",
            )
            tr_dir = brain_dir / cid / ".system_generated" / "logs"
            tr_dir.mkdir(parents=True)
            (tr_dir / "transcript.jsonl").write_text(
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Build cache layer</USER_REQUEST>"}) + "\n"
                + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Done implementing cache layer."}) + "\n",
                encoding="utf-8",
            )

            summaries_db = base / "conversation_summaries.db"
            con = sqlite3.connect(str(summaries_db))
            con.execute(
                "CREATE TABLE conversation_summaries ("
                "conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, step_count INTEGER, "
                "last_modified_time TEXT, workspace_uris TEXT, status TEXT, project_id TEXT, "
                "parent_conversation_id TEXT, nesting_depth INTEGER, not_fully_idle INTEGER, "
                "killed INTEGER, last_user_input_time TEXT, app_data_dir TEXT)"
            )
            con.execute(
                "CREATE TABLE conversations_fts (conversation_id TEXT, project TEXT, archived INTEGER, chunk_index INTEGER)"
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, "Initial Auto Title", "Build cache layer", 2, "2026-12-20T10:00:00+00:00",
                 '["file:///workspace/demo-project"]', "IDLE", "p1", "", 0, 0, 0,
                 "2026-12-20T09:59:00+00:00", "antigravity"),
            )
            con.execute(
                "INSERT INTO conversations_fts VALUES (?, ?, ?, ?)",
                (cid, "demo-project", 0, -1),
            )
            con.commit()
            con.close()

            with (
                mock.patch("workhub.conv_source.AGY_SUMMARIES_DB", summaries_db),
                mock.patch("workhub.conv_source.AGY_ANNOTATIONS_DIR", annotations_dir),
                mock.patch("workhub.conv_source.PROJECTS_DIR", projects_dir),
                mock.patch("workhub.conv_source.BRAIN_DIR", brain_dir),
                mock.patch("workhub.conv_source.CLI_BRAIN_DIR", cli_brain_dir),
            ):
                db = WorkHubDB(data_dir)
                rows1 = sync_conversations_snapshot(db, [], include_archived=False, allow_rpc=False)
                rows2 = sync_conversations_snapshot(db, [], include_archived=False, allow_rpc=False)

            self.assertEqual(len(rows1), 1)
            self.assertEqual(len(rows2), 1)
            self.assertEqual(rows1[0]["project_name"], "demo-project")
            self.assertEqual(db.count_outbox(), 0)
            pending_jobs = db.run_read(lambda c: c.execute("SELECT COUNT(*) FROM title_jobs").fetchone()[0])
            self.assertEqual(pending_jobs, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
