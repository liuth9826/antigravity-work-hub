"""Self-contained tests for LLM client redaction, fallback, manual lock guard, and sync outbox."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workhub.conversation_sync import apply_patch, flush_outbox, get_sync_mode, probe_env
from workhub.db import WorkHubDB, load_state_json
from workhub.deepseek_client import (
    DEFAULT_THINKING_MODE,
    build_chat_completions_url,
    generate_core_title,
    redact_secrets,
    resolve_api_key,
    test_llm_connection,
)
from workhub.worker import run_single_title_job


class _FakeHTTPResp:
    def __init__(self, body: dict, status: int = 200) -> None:
        self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResp:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class TestDeepSeekAndSync(unittest.TestCase):
    def test_secret_redaction(self) -> None:
        fake_key = "sk-" + "1234567890abcdef1234567890"
        fake_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6" + ".xyz"
        raw = (
            f"key={fake_key} Authorization: Bearer {fake_jwt} "
            "password=supersecretpass url=https://admin:hunter2@db.internal/app"
        )
        red = redact_secrets(raw)
        self.assertNotIn(fake_key, red)
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6", red)
        self.assertNotIn("supersecretpass", red)
        self.assertNotIn("hunter2", red)
        self.assertIn("[REDACTED", red)

    def test_locked_title_never_calls_deepseek(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = WorkHubDB(Path(td))
            db.upsert_conversation(
                "cid-lock",
                {
                    "core_title": "用户自定义标题",
                    "core_title_locked": 1,
                    "core_title_source": "user_ui",
                    "prefix_text": "◆ 待确认",
                },
            )
            with mock.patch("workhub.worker.generate_core_title") as mocked:
                res = run_single_title_job(db, Path(td), "cid-lock", force=False)
                mocked.assert_not_called()
                self.assertTrue(res.get("skipped"))

    def test_no_key_falls_back_gracefully(self) -> None:
        with mock.patch("workhub.deepseek_client.resolve_api_key", return_value=("", "none")):
            res = generate_core_title(
                project_name="demo-app",
                current_core_title="",
                raw_title="demo-app - Fix Race Condition",
                first_user_input="帮我修复并发竞态问题",
                last_user_input="",
                last_assistant_snippet="",
            )
            self.assertFalse(res["ok"])
            self.assertTrue(res["fallback"])
            self.assertEqual(res["source"], "heuristic")
            self.assertTrue(res["core_title"])

    def test_outbox_fallback_when_ls_env_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = WorkHubDB(Path(td))
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}):
                probe = probe_env("test", db, test_rpc=True)
                self.assertFalse(probe["has_csrf"])
                self.assertFalse(probe["rpc_ok"])
                r1 = apply_patch(db, "cid-1", {"title": "◆ 待确认 · 测试"}, reason="step")
                r2 = apply_patch(db, "cid-1", {"pinned": True}, reason="pin")
                self.assertTrue(r1["queued"])
                self.assertTrue(r2["queued"])
                items = db.get_outbox_items()
                self.assertEqual(len(items), 1)
                self.assertIn("title", items[0]["patch_json"])
                self.assertIn("pinned", items[0]["patch_json"])

    def test_build_chat_completions_url(self) -> None:
        self.assertEqual(
            build_chat_completions_url("https://api.deepseek.com"),
            "https://api.deepseek.com/v1/chat/completions",
        )
        self.assertEqual(
            build_chat_completions_url("https://api.deepseek.com/v1"),
            "https://api.deepseek.com/v1/chat/completions",
        )
        self.assertEqual(
            build_chat_completions_url("https://api.deepseek.com/v1/"),
            "https://api.deepseek.com/v1/chat/completions",
        )
        self.assertEqual(
            build_chat_completions_url("https://gateway.example.com/api/v3"),
            "https://gateway.example.com/api/v3/chat/completions",
        )
        self.assertEqual(
            build_chat_completions_url("https://alt.example.com/api/v4/"),
            "https://alt.example.com/api/v4/chat/completions",
        )
        self.assertEqual(
            build_chat_completions_url("https://gw.example.com/custom/chat/completions"),
            "https://gw.example.com/custom/chat/completions",
        )

    def test_env_key_precedence_ignores_openai_key(self) -> None:
        env = {"OPENAI_API_KEY": "sk-ignore-me", "DEEPSEEK_API_KEY": "sk-ds"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(resolve_api_key(), ("sk-ds", "env:DEEPSEEK_API_KEY"))
        env2 = {"DEEPSEEK_API_KEY": "sk-ds", "WORK_HUB_DEEPSEEK_API_KEY": "sk-whds"}
        with mock.patch.dict(os.environ, env2, clear=True):
            self.assertEqual(resolve_api_key(), ("sk-whds", "env:WORK_HUB_DEEPSEEK_API_KEY"))
        env3 = {
            "DEEPSEEK_API_KEY": "sk-ds",
            "WORK_HUB_DEEPSEEK_API_KEY": "sk-whds",
            "WORK_HUB_LLM_API_KEY": "sk-llm",
        }
        with mock.patch.dict(os.environ, env3, clear=True):
            self.assertEqual(resolve_api_key(), ("sk-llm", "env:WORK_HUB_LLM_API_KEY"))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-only-openai"}, clear=True):
            self.assertEqual(resolve_api_key(), ("", "none"))

    def test_http_400_retries_without_response_format_and_parses_fenced_json(self) -> None:
        seen_payloads: list[dict] = []

        def fake_urlopen(req, timeout=8.0):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if len(seen_payloads) == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"error":"response_format unsupported"}'),
                )
            return _FakeHTTPResp(
                {
                    "choices": [
                        {"message": {"content": '```json\n{"changed": true, "core_title": "网关适配配置"}\n```'}}
                    ]
                }
            )

        with mock.patch("workhub.deepseek_client.resolve_api_key", return_value=("sk-test-key", "env:TEST")):
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = generate_core_title(
                    project_name="",
                    current_core_title="",
                    raw_title="test",
                    first_user_input="配置自定义模型网关",
                    last_user_input="",
                    last_assistant_snippet="",
                    base_url="https://gateway.example.com/api/v3",
                    model="custom-model-v1",
                )
        self.assertTrue(res["ok"])
        self.assertEqual(res["core_title"], "网关适配配置")
        self.assertEqual(len(seen_payloads), 2)
        self.assertIn("response_format", seen_payloads[0])
        self.assertNotIn("response_format", seen_payloads[1])

    def test_plain_single_line_title_fallback(self) -> None:
        def fake_urlopen(_req, timeout=8.0):
            return _FakeHTTPResp({"choices": [{"message": {"content": "自定义网关配置"}}]})

        with mock.patch("workhub.deepseek_client.resolve_api_key", return_value=("sk-test-key", "env:TEST")):
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = generate_core_title(
                    project_name="",
                    current_core_title="",
                    raw_title="raw",
                    first_user_input="配置网关",
                    last_user_input="",
                    last_assistant_snippet="",
                    is_drift_check=False,
                )
        self.assertTrue(res["ok"])
        self.assertEqual(res["core_title"], "自定义网关配置")

    def test_test_llm_connection_retries_422_and_never_leaks_key(self) -> None:
        seen_payloads: list[dict] = []
        secret = "sk-" + "supersecretvalue1234567890"

        def fake_urlopen(req, timeout=8.0):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if len(seen_payloads) == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    422,
                    "Unprocessable Entity",
                    {},
                    io.BytesIO(b"no response_format"),
                )
            return _FakeHTTPResp({"choices": [{"message": {"content": '{"ok": true}'}}]}, status=200)

        with mock.patch("workhub.deepseek_client.resolve_api_key", return_value=(secret, "env:TEST")):
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = test_llm_connection("https://gateway.example.com/api/v3", "custom-model-v1")
        self.assertTrue(res["ok"])
        self.assertEqual(res["endpoint"], "https://gateway.example.com/api/v3/chat/completions")
        self.assertEqual(res["model"], "custom-model-v1")
        self.assertNotIn(secret, json.dumps(res))
        self.assertIn("response_format", seen_payloads[0])
        self.assertNotIn("response_format", seen_payloads[1])

    def test_cli_config_llm_persists_isolated_state(self) -> None:
        ctl = ROOT / "bin" / "workhub-ctl"
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [
                    str(ctl),
                    "--data-dir",
                    td,
                    "config-llm",
                    "--base-url",
                    "https://gateway.example.com/api/v3",
                    "--model",
                    "custom-model-v1",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["saved"])
            self.assertEqual(out["llm"]["endpoint"], "https://gateway.example.com/api/v3/chat/completions")
            saved = load_state_json(Path(td))["work_hub_prefs"]
            self.assertEqual(saved["deepseek_base_url"], "https://gateway.example.com/api/v3")
            self.assertEqual(saved["deepseek_model"], "custom-model-v1")

    def test_max_thinking_payload_and_ai_summary_fields(self) -> None:
        seen_payloads: list[dict] = []

        def fake_urlopen(req, timeout=45.0):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResp(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {
                                        "changed": True,
                                        "core_title": "修复并发竞态问题",
                                        "ai_summary": "已定位订单 ID 获取的竞态风险，待确认修复方案。",
                                        "ai_next_action": "请提供接口源码路径后继续排查。",
                                    },
                                    ensure_ascii=False,
                                )
                            },
                        }
                    ],
                    "usage": {"completion_tokens_details": {"reasoning_tokens": 512}},
                }
            )

        with mock.patch("workhub.deepseek_client.resolve_api_key", return_value=("sk-test-key", "env:TEST")):
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = generate_core_title(
                    project_name="demo-app",
                    current_core_title="",
                    raw_title="raw",
                    first_user_input="修复并发竞态",
                    last_user_input="",
                    last_assistant_snippet="",
                    thinking_mode="max",
                )
        self.assertTrue(res["ok"])
        self.assertEqual(seen_payloads[0]["thinking"], {"type": "enabled"})
        self.assertEqual(seen_payloads[0]["reasoning_effort"], "max")
        self.assertEqual(seen_payloads[0]["max_tokens"], 4096)
        self.assertEqual(res["thinking_mode"], "max")
        self.assertEqual(res["reasoning_tokens"], 512)
        self.assertEqual(res["core_title"], "修复并发竞态问题")
        self.assertIn("竞态风险", res["ai_summary"])
        self.assertIn("接口源码路径", res["ai_next_action"])

    def test_stepwise_400_strips_rf_then_effort_then_thinking(self) -> None:
        seen_payloads: list[dict] = []

        def fake_urlopen(req, timeout=45.0):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if len(seen_payloads) <= 3:
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"error":"unsupported parameter"}'),
                )
            return _FakeHTTPResp(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {"changed": True, "core_title": "兼容网关降级", "ai_summary": "完成兼容降级。"},
                                    ensure_ascii=False,
                                )
                            },
                        }
                    ]
                }
            )

        with mock.patch("workhub.deepseek_client.resolve_api_key", return_value=("sk-test-key", "env:TEST")):
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = generate_core_title(
                    project_name="",
                    current_core_title="",
                    raw_title="raw",
                    first_user_input="测试兼容网关",
                    last_user_input="",
                    last_assistant_snippet="",
                    thinking_mode="max",
                )
        self.assertTrue(res["ok"])
        self.assertEqual(len(seen_payloads), 4)
        self.assertIn("response_format", seen_payloads[0])
        self.assertNotIn("response_format", seen_payloads[1])
        self.assertIn("reasoning_effort", seen_payloads[1])
        self.assertNotIn("reasoning_effort", seen_payloads[2])
        self.assertIn("thinking", seen_payloads[2])
        self.assertNotIn("thinking", seen_payloads[3])

    def test_db_migration_adds_ai_summary_columns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "workhub.db"
            con = sqlite3.connect(str(db_path))
            con.execute(
                "CREATE TABLE conversations_state ("
                "conversation_id TEXT PRIMARY KEY, "
                "project_id TEXT NOT NULL DEFAULT 'outside-of-project', "
                "bucket TEXT NOT NULL DEFAULT 'review', "
                "core_title TEXT NOT NULL DEFAULT '', "
                "local_archived INTEGER NOT NULL DEFAULT 0, "
                "pinned INTEGER NOT NULL DEFAULT 0, "
                "archived INTEGER NOT NULL DEFAULT 0, "
                "last_activity_at REAL NOT NULL DEFAULT 0, "
                "updated_at REAL NOT NULL DEFAULT 0"
                ")"
            )
            con.execute("INSERT INTO conversations_state (conversation_id, core_title) VALUES ('old-1', '旧记录')")
            con.commit()
            con.close()
            db = WorkHubDB(Path(td))
            row = db.get_conversation("old-1")
            self.assertIsNotNone(row)
            self.assertEqual(row["ai_summary"], "")
            self.assertEqual(row["ai_next_action"], "")
            db.upsert_conversation("old-1", {"ai_summary": "新摘要", "ai_next_action": "请确认"})
            row2 = db.get_conversation("old-1")
            self.assertEqual(row2["ai_summary"], "新摘要")
            self.assertEqual(row2["ai_next_action"], "请确认")

    def test_cli_config_llm_thinking_max(self) -> None:
        ctl = ROOT / "bin" / "workhub-ctl"
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [str(ctl), "--data-dir", td, "config-llm", "--thinking", "max"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["llm"]["thinking_mode"], "max")
            saved = load_state_json(Path(td))["work_hub_prefs"]
            self.assertEqual(saved["deepseek_thinking_mode"], "max")

    def test_flush_outbox_drops_404_and_backoffs_500_and_sidecar_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = WorkHubDB(Path(td))
            db.set_meta("env_probe_sidecar", {"rpc_ok": True, "has_ls_addr": True, "has_csrf": True})
            mode = get_sync_mode(db)
            self.assertEqual(mode["mode"], "direct_sidecar")

            db.enqueue_outbox("cid-404", {"title": "已删对话"}, reason="test")
            db.enqueue_outbox("cid-500", {"title": "临时失败"}, reason="test")

            def fake_rpc(method: str, body: dict, timeout: float = 4.0):
                cid = body.get("conversationId")
                if method == "GetConversation":
                    return False, 404 if cid == "cid-404" else 500, "err"
                if cid == "cid-404":
                    return False, 404, "http_404"
                return False, 500, "http_500"

            with mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999", "ANTIGRAVITY_CSRF_TOKEN": "tok"}):
                with mock.patch("workhub.conversation_sync.call_conversation_service", side_effect=fake_rpc):
                    res = flush_outbox(db, include_delayed=False)

            self.assertEqual(res["dropped"], 1)
            self.assertEqual(res["failed"], 1)
            self.assertEqual(res["pending"], 1)
            self.assertEqual(len(db.get_outbox_items(ready_only=True)), 0)
            all_items = db.get_outbox_items(ready_only=False)
            self.assertEqual(len(all_items), 1)
            self.assertEqual(all_items[0]["conversation_id"], "cid-500")
            self.assertGreater(all_items[0]["not_before"], 0)

    def test_flush_outbox_success_updates_synced_title_and_clears_row(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = WorkHubDB(Path(td))
            db.upsert_conversation("cid-ok", {"core_title": "清理旧前缀", "prefix_text": ""})
            db.enqueue_outbox("cid-ok", {"title": "清理旧前缀"}, reason="test")

            def fake_rpc(method: str, body: dict, timeout: float = 4.0):
                if method == "GetConversation":
                    return True, 200, {"conversation": {"annotations": {"title": ""}}}
                return True, 200, {}

            with mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999", "ANTIGRAVITY_CSRF_TOKEN": "tok"}):
                with mock.patch("workhub.conversation_sync.call_conversation_service", side_effect=fake_rpc):
                    res = flush_outbox(db, include_delayed=False)

            self.assertTrue(res["ok"])
            self.assertEqual(res["flushed"], 1)
            self.assertEqual(db.count_outbox(), 0)
            row = db.get_conversation("cid-ok")
            self.assertEqual(row["last_synced_full_title"], "清理旧前缀")

    def test_default_thinking_mode_is_auto_and_linux_skips_keychain(self) -> None:
        self.assertEqual(DEFAULT_THINKING_MODE, "auto")
        with mock.patch("workhub.deepseek_client.sys.platform", "linux"):
            with mock.patch.dict(os.environ, {"USER": "alice"}, clear=True):
                with mock.patch("workhub.deepseek_client.subprocess.run") as mocked_run:
                    key, src = resolve_api_key()
        self.assertEqual((key, src), ("", "none"))
        mocked_run.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
