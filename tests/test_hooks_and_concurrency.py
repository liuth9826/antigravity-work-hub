"""Tests for non-blocking hooks, POSIX fast-path, detached slow worker EOF, and 16-process concurrency."""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workhub.db import WorkHubDB

HOOK_BIN = ROOT / "bin" / "workhub-hook"


class TestHooksAndConcurrency(unittest.TestCase):
    def _run_hook(self, payload: dict, env: dict[str, str]) -> tuple[float, dict]:
        t0 = time.perf_counter()
        proc = subprocess.run(
            [str(HOOK_BIN)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            timeout=5,
            check=False,
        )
        ms = (time.perf_counter() - t0) * 1000
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = json.loads(proc.stdout.strip() or "{}")
        return ms, out

    def _base_env(self, td: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k != "ANTIGRAVITY_ROOT_CONVERSATION_ID"}
        env["PLUGIN_DATA"] = td
        env["WORKHUB_DISABLE_WORKER_SPAWN"] = "1"
        return env

    def test_preinvocation_nonzero_fast_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = self._base_env(td)
            times = []
            for i in range(1, 16):
                ms, out = self._run_hook(
                    {"hookEventName": "PreInvocation", "conversationId": "conv-fast", "invocationNum": i},
                    env,
                )
                self.assertEqual(out, {})
                times.append(ms)
            times.sort()
            p95 = times[int(len(times) * 0.95) - 1]
            print(f"[hook] PreInvocation(>0) p95={p95:.2f}ms (max={times[-1]:.2f}ms)")
            self.assertLess(p95, 25.0)

    def test_stop_with_slow_detached_worker_does_not_block(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            slow_worker = Path(td) / "slow_worker.py"
            slow_worker.write_text("import time\ntime.sleep(2.5)\n", encoding="utf-8")
            env = {
                **os.environ,
                "PLUGIN_DATA": td,
                "WORKHUB_WORKER_SCRIPT": str(slow_worker),
                "ANTIGRAVITY_ROOT_CONVERSATION_ID": "conv-stop",
            }
            ms, out = self._run_hook(
                {
                    "hookEventName": "Stop",
                    "conversationId": "conv-stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                },
                env,
            )
            print(f"[hook] Stop (with 2.5s detached worker) returned in {ms:.1f}ms")
            self.assertEqual(out, {})  # Strict invariant: NEVER return 'continue'!
            self.assertLess(ms, 400.0)

    def test_16_concurrent_hook_processes_zero_lock_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = self._base_env(td)

            def fire(idx: int) -> None:
                ms, out = self._run_hook(
                    {
                        "hookEventName": "PostToolUse",
                        "conversationId": f"conv-c-{idx % 6}",
                        "toolCall": {
                            "name": "update_steps",
                            "args": {
                                "steps": [
                                    {"status": "done", "title": f"Step {idx}"},
                                    {"status": "pending", "title": "Next"},
                                ]
                            },
                        },
                    },
                    env,
                )
                self.assertEqual(out, {})

            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
                futs = [pool.submit(fire, i) for i in range(16)]
                for f in futs:
                    f.result()

            db = WorkHubDB(Path(td))
            rows = db.list_conversations(include_archived=True)
            self.assertEqual(len(rows), 6)
            # Plan B: update_steps no longer churns native sidebar outbox when prefix stays empty.
            self.assertEqual(db.count_outbox(), 0)

    def test_pretooluse_ask_question_sets_needs_you_and_allows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = self._base_env(td)
            _, out = self._run_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-q",
                    "toolCall": {
                        "name": "ask_question",
                        "args": {"questions": [{"question": "选择哪个方案?", "options": ["A", "B"]}]},
                    },
                },
                env,
            )
            self.assertEqual(out.get("decision"), "allow")
            db = WorkHubDB(Path(td))
            row = db.get_conversation("conv-q")
            self.assertEqual(row["bucket"], "needs_you")
            self.assertEqual(row["prefix_text"], "◆ 待拍板")

    def test_subagent_conversation_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = self._base_env(td)
            env["ANTIGRAVITY_ROOT_CONVERSATION_ID"] = "parent-conv"
            _, out = self._run_hook(
                {
                    "hookEventName": "Stop",
                    "conversationId": "child-subagent",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                },
                env,
            )
            self.assertEqual(out, {})
            db = WorkHubDB(Path(td))
            self.assertIsNone(db.get_conversation("child-subagent"))

    def test_stop_clears_needs_you_prefix_and_enqueues_clean_title(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = self._base_env(td)
            tr = Path(td) / "transcript.jsonl"
            tr.write_text(
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Refactor helper module</USER_REQUEST>"}) + "\n"
                + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Refactoring finished."}) + "\n",
                encoding="utf-8",
            )
            _, out1 = self._run_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-clear",
                    "transcriptPath": str(tr),
                    "toolCall": {
                        "name": "ask_question",
                        "args": {"questions": [{"question": "Pick one?", "options": ["A", "B"]}]},
                    },
                },
                env,
            )
            self.assertEqual(out1.get("decision"), "allow")
            db = WorkHubDB(Path(td))
            db.upsert_conversation("conv-clear", {"core_title": "重构辅助模块", "last_synced_full_title": "◆ 待拍板 · 重构辅助模块"})
            # Clear pending_tool to simulate the user having answered before the turn stops.
            _, out2 = self._run_hook(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-clear",
                    "transcriptPath": str(tr),
                    "toolCall": {"name": "ask_question", "args": {}},
                },
                env,
            )
            self.assertEqual(out2, {})
            _, out3 = self._run_hook(
                {
                    "hookEventName": "Stop",
                    "conversationId": "conv-clear",
                    "transcriptPath": str(tr),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                },
                env,
            )
            self.assertEqual(out3, {})
            row = db.get_conversation("conv-clear")
            self.assertEqual(row["prefix_text"], "")
            items = db.get_outbox_items()
            self.assertEqual(len(items), 1)
            self.assertEqual(json.loads(items[0]["patch_json"])["title"], "重构辅助模块")


if __name__ == "__main__":
    unittest.main(verbosity=2)
