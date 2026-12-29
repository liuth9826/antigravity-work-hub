#!/usr/bin/env python3
"""Synchronous <25ms lifecycle hook handler for Work Hub.

Invariants:
- NEVER makes network calls (DeepSeek / ConversationService happen in detached worker.py).
- NEVER blocks stdout EOF when spawning worker (close_fds=True, DEVNULL stdio, start_new_session=True).
- Stop ALWAYS outputs {} (never 'continue', avoiding conflicts with other Stop hooks).
- Fail-open on any unexpected error.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# Allow running directly as a script.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workhub.conv_source import _read_pbtxt_annotation, load_project_names
from workhub.conversation_sync import probe_env
from workhub.db import WorkHubDB, load_state_json
from workhub.docs_service import classify_doc, is_doc_filename, topic_key
from workhub.paths import ARCHIVE_DIR, BRAIN_DIR, PLUGIN_ROOT, resolve_data_dir
from workhub.state_machine import (
    PREFIX_CONFIRM,
    PREFIX_DECISION,
    PREFIX_RUNNING,
    build_signals,
    classify_conversation,
    clean_core_title,
    compute_drift_score,
    format_native_title,
    is_greeting_only,
)
from workhub.transcript_parser import (
    EDIT_TOOL_NAMES,
    INTERACTIVE_TOOLS,
    extract_question_preview,
    parse_transcript_incremental,
    parse_steps_arg,
)


def _spawn_worker(data_dir: Path) -> None:
    if os.environ.get("WORKHUB_DISABLE_WORKER_SPAWN") == "1":
        return
    worker_script = Path(
        os.environ.get("WORKHUB_WORKER_SCRIPT") or (PLUGIN_ROOT / "workhub" / "worker.py")
    )
    if not worker_script.is_file():
        return
    py_bin = sys.executable or shutil.which("python3") or "python3"
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{PLUGIN_ROOT}:{env.get('PYTHONPATH', '')}".rstrip(":")
    try:
        subprocess.Popen(
            [py_bin, str(worker_script), "--data-dir", str(data_dir)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=env,
        )
    except Exception:
        pass


def _should_enqueue_title(prev: dict[str, Any], *, is_stop: bool, now: float) -> tuple[bool, str, int]:
    if int(prev.get("core_title_locked") or 0):
        return False, "", 0
    source = str(prev.get("core_title_source") or "none")
    first_in = str(prev.get("first_user_input") or "")
    last_in = str(prev.get("last_user_input") or "")
    user_turns = int(prev.get("user_turn_count") or 0)
    last_titled_turn = int(prev.get("last_titled_turn_count") or 0)
    last_titled_at = float(prev.get("last_titled_at") or 0.0)

    if source in ("none", "antigravity_auto", "heuristic"):
        # Initial DeepSeek core title once intent is clear.
        candidate = last_in or first_in
        if (is_stop and not is_greeting_only(candidate)) or (len(candidate) >= 14 and not is_greeting_only(candidate)):
            return True, "initial", 5
        return False, "", 0

    if source == "deepseek" and (user_turns - last_titled_turn) >= 3 and (now - last_titled_at) >= 180.0:
        if len(last_in) >= 16 and not is_greeting_only(last_in):
            try:
                base_tokens = json.loads(prev.get("last_titled_tokens_json") or "[]")
            except Exception:
                base_tokens = []
            recent_text = f"{last_in} {prev.get('current_step_title') or ''}"
            if compute_drift_score(base_tokens, recent_text) >= 0.78:
                return True, "drift", 10
    return False, "", 0


def _maybe_probe_hook_env(db: WorkHubDB, now: float) -> None:
    existing = db.get_meta("env_probe_hook")
    if isinstance(existing, dict) and existing.get("probed_at"):
        # Re-probe only once per 30 minutes (boolean only, never writes secrets).
        last_ts = float(db.get_meta("env_probe_hook_ts") or 0.0)
        if now - last_ts < 1800:
            return
    # Skip network RPC inside hook to keep hook <25ms; worker verifies RPC if env exists.
    probe_env("hook", db, test_rpc=False)
    db.set_meta("env_probe_hook_ts", now)


def _detect_project_from_payload(payload: dict[str, Any], prev: dict[str, Any] | None) -> tuple[str, str]:
    pid = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip() or str((prev or {}).get("project_id") or "outside-of-project")
    pmap = load_project_names()
    pname = pmap.get(pid) or str((prev or {}).get("project_name") or ("独立对话" if pid == "outside-of-project" else pid[:8]))
    return pid, pname


def _handle_event(payload: dict[str, Any]) -> dict[str, Any]:
    event = str(payload.get("hookEventName") or "")
    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return {"decision": "allow"} if event == "PreToolUse" else {}

    # Skip child/subagent sessions so parent titles and inbox stay clean.
    root_id = os.environ.get("ANTIGRAVITY_ROOT_CONVERSATION_ID", "").strip()
    if root_id and root_id != conv_id:
        return {"decision": "allow"} if event == "PreToolUse" else {}

    if event == "PreInvocation" and int(payload.get("invocationNum") or 0) != 0:
        return {}

    data_dir = resolve_data_dir(os.environ.get("PLUGIN_DATA") or None)
    db = WorkHubDB(data_dir)
    now = time.time()
    _maybe_probe_hook_env(db, now)

    prefs = load_state_json(data_dir).get("work_hub_prefs", {})
    title_sync_enabled = bool(prefs.get("title_sync_enabled", True))

    prev = db.get_conversation(conv_id)
    if not prev or not prev.get("observed_initial_title"):
        pb = _read_pbtxt_annotation(conv_id)
        pb_title = str(pb.get("title") or "").strip()
        if pb_title:
            if not prev:
                prev = {}
            prev = {**prev, "observed_initial_title": pb_title, "native_title_observed": pb_title}
            if not prev.get("core_title") or prev.get("core_title") in ("新任务", "未命名任务"):
                prev["core_title"] = clean_core_title(pb_title, project_name=prev.get("project_name") or "", max_width=24)
                prev["core_title_source"] = "antigravity_auto"
    project_id, project_name = _detect_project_from_payload(payload, prev)
    tr_raw = str(payload.get("transcriptPath") or (prev or {}).get("transcript_path") or "")
    tr_path = Path(tr_raw) if tr_raw else (BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl")

    fields: dict[str, Any] = {
        "project_id": project_id,
        "project_name": project_name,
        "transcript_path": str(tr_path) if tr_path else "",
        "last_hook_event": event,
        "last_hook_at": now,
        "last_activity_at": now,
        "updated_at": now,
    }
    if prev and prev.get("observed_initial_title"):
        fields["observed_initial_title"] = str(prev["observed_initial_title"])
        fields["native_title_observed"] = str(prev.get("native_title_observed") or prev["observed_initial_title"])
    if prev and prev.get("core_title_source") == "antigravity_auto":
        fields["core_title_source"] = "antigravity_auto"
    should_spawn = False
    enqueue_title = False
    outbox_not_before = 0.0

    if event == "SessionStart":
        if not prev:
            fields.update({"bucket": "in_progress", "substate": "running", "prefix_text": PREFIX_RUNNING, "core_title": "新任务", "core_title_source": "none"})
        db.upsert_conversation(conv_id, fields)
        return {}

    if event == "PreInvocation":
        last_in = str(payload.get("lastUserInput") or "").strip()[:400]
        first_in = str((prev or {}).get("first_user_input") or last_in)[:400]
        user_turns = int((prev or {}).get("user_turn_count") or 0) + 1
        steps_done = int((prev or {}).get("steps_done") or 0)
        steps_total = int((prev or {}).get("steps_total") or 0)
        prefix = PREFIX_RUNNING
        core = str((prev or {}).get("core_title") or "") or clean_core_title(last_in or "新任务", project_name=project_name, max_width=20)
        fields.update(
            {
                "is_running": 1,
                "fully_idle": 0,
                "pending_tool": "",
                "pending_tool_since": 0.0,
                "manual_bucket": None,
                "termination_reason": "",
                "last_error_text": "",
                "bucket": "in_progress",
                "substate": "steps" if (steps_total > 0 and steps_done < steps_total) else "running",
                "reason_text": f"进行中 · 步骤 {steps_done}/{steps_total}" if (steps_total > 0 and steps_done < steps_total) else "正在执行",
                "prefix_text": prefix,
                "core_title": core,
                "first_user_input": first_in,
                "last_user_input": last_in,
                "user_turn_count": user_turns,
            }
        )
        db.upsert_conversation(conv_id, fields)
        merged = {**(prev or {}), **fields}
        enqueue_title, reason, prio = _should_enqueue_title(merged, is_stop=False, now=now)
        if enqueue_title:
            db.enqueue_title_job(conv_id, reason, prio)
            should_spawn = True
        desired_full = format_native_title(prefix, core)
        prev_prefix = str((prev or {}).get("prefix_text") or "")
        prev_synced = str((prev or {}).get("last_synced_full_title") or "")
        if title_sync_enabled and (prev_prefix != prefix or (prev_synced and prev_synced != desired_full)):
            db.enqueue_outbox(conv_id, {"title": desired_full}, reason="pre_invocation")
            should_spawn = True
        if should_spawn:
            _spawn_worker(data_dir)
        return {}

    if event == "PreToolUse":
        tc = payload.get("toolCall") or {}
        tname = str(tc.get("name") or "")
        targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        if tname in INTERACTIVE_TOOLS:
            is_decision = tname == "ask_question"
            prefix = PREFIX_DECISION if is_decision else PREFIX_CONFIRM
            qprev = extract_question_preview(tname, targs)
            fields.update(
                {
                    "pending_tool": tname,
                    "pending_tool_since": now,
                    "bucket": "needs_you",
                    "substate": "decision" if is_decision else "confirm",
                    "reason_text": f"等待回答 {tname}" if is_decision else f"等待确认 {tname}",
                    "prefix_text": prefix,
                }
            )
            if qprev:
                fields["last_assistant_snippet"] = qprev
            db.upsert_conversation(conv_id, fields)
            if title_sync_enabled:
                core = str((prev or {}).get("core_title") or "未命名任务")
                outbox_not_before = (now + 2.0) if tname == "exit_plan_mode" else 0.0
                db.enqueue_outbox(conv_id, {"title": format_native_title(prefix, core)}, reason=f"pre_tool:{tname}", not_before=outbox_not_before)
                _spawn_worker(data_dir)
        return {"decision": "allow"}

    if event == "PostToolUse":
        tc = payload.get("toolCall") or {}
        tname = str(tc.get("name") or "")
        targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        if tname == "update_steps":
            steps, done, total, current = parse_steps_arg(targs)
            if total > 0:
                prefix = PREFIX_RUNNING
                fields.update(
                    {
                        "steps_json": json.dumps(steps, ensure_ascii=False),
                        "steps_done": done,
                        "steps_total": total,
                        "current_step_title": current,
                        "prefix_text": prefix,
                        "bucket": "in_progress",
                        "substate": "steps" if done < total else "running",
                        "reason_text": f"进行中 · 步骤 {done}/{total}" if done < total else "步骤已更新",
                    }
                )
                db.upsert_conversation(conv_id, fields)
                if title_sync_enabled and prev and str(prev.get("prefix_text") or "") != prefix:
                    core = str(prev.get("core_title") or "未命名任务")
                    db.enqueue_outbox(conv_id, {"title": format_native_title(prefix, core)}, reason="update_steps")
                    should_spawn = True
        elif tname in INTERACTIVE_TOOLS:
            prefix = PREFIX_RUNNING
            fields.update({"pending_tool": "", "pending_tool_since": 0.0, "prefix_text": prefix, "bucket": "in_progress", "substate": "running", "reason_text": "继续执行"})
            db.upsert_conversation(conv_id, fields)
            if title_sync_enabled and prev and str(prev.get("prefix_text") or "") != prefix:
                core = str(prev.get("core_title") or "未命名任务")
                db.enqueue_outbox(conv_id, {"title": format_native_title(prefix, core)}, reason=f"post_tool:{tname}")
                should_spawn = True
        elif tname in EDIT_TOOL_NAMES:
            edited_cnt = int((prev or {}).get("files_edited_in_turn") or 0) + 1
            fields["files_edited_in_turn"] = edited_cnt
            raw_path = str(targs.get("Path") or targs.get("path") or targs.get("TargetFile") or "").strip()
            if raw_path:
                rp = Path(raw_path)
                if is_doc_filename(rp.name) and (BRAIN_DIR in rp.parents or ARCHIVE_DIR in rp.parents):
                    try:
                        prev_docs = json.loads((prev or {}).get("linked_doc_keys_json") or "[]")
                    except Exception:
                        prev_docs = []
                    src = "archive" if ARCHIVE_DIR in rp.parents else "conversation"
                    k = topic_key(rp, source=src, conv_id=conv_id, category=classify_doc(rp, src))
                    if k and k not in prev_docs:
                        prev_docs.append(k)
                        fields["linked_doc_keys_json"] = json.dumps(prev_docs, ensure_ascii=False)
            db.upsert_conversation(conv_id, fields)
        if should_spawn:
            _spawn_worker(data_dir)
        return {}

    if event == "Stop":
        term_reason = str(payload.get("terminationReason") or "NO_TOOL_CALL")
        fully_idle = bool(payload.get("fullyIdle", True))
        err_text = str(payload.get("error") or "").strip()[:240]
        parsed = parse_transcript_incremental(tr_path, prev)
        sig = parsed["signals"]

        linked_docs = []
        try:
            linked_docs = json.loads((prev or {}).get("linked_doc_keys_json") or "[]")
        except Exception:
            linked_docs = []

        decision = classify_conversation(
            build_signals(
                archived=(prev or {}).get("archived"),
                local_archived=(prev or {}).get("local_archived"),
                manual_bucket=(prev or {}).get("manual_bucket"),
                pending_tool=sig.get("pending_tool") or (prev or {}).get("pending_tool") or "",
                pending_tool_since=sig.get("pending_tool_since") or (prev or {}).get("pending_tool_since") or 0.0,
                termination_reason=term_reason,
                last_step_status=sig.get("last_step_status") or "",
                last_error_text=err_text or sig.get("last_error_text") or "",
                is_running=0 if fully_idle else 1,
                fully_idle=fully_idle,
                steps_done=sig.get("steps_done") or 0,
                steps_total=sig.get("steps_total") or 0,
                last_activity_at=now,
                last_hook_at=now,
                last_user_view_at=(prev or {}).get("last_user_view_at") or 0.0,
                user_acked_at=(prev or {}).get("user_acked_at") or 0.0,
                files_edited_in_turn=sig.get("files_edited_in_turn") or (prev or {}).get("files_edited_in_turn") or 0,
                linked_docs_count=len(linked_docs),
                user_turn_count=sig.get("user_turn_count") or (prev or {}).get("user_turn_count") or 0,
                last_assistant_snippet=sig.get("last_assistant_snippet") or (prev or {}).get("last_assistant_snippet") or "",
                marked_as_unread=1,
            ),
            now_ts=now,
        )

        core = str((prev or {}).get("core_title") or "") or clean_core_title(
            sig.get("first_user_input") or sig.get("last_user_input") or "新任务",
            project_name=project_name,
            max_width=20,
        )
        fields.update(
            {
                "is_running": 0 if fully_idle else 1,
                "fully_idle": 1 if fully_idle else 0,
                "termination_reason": term_reason,
                "bucket": decision.bucket,
                "substate": decision.substate,
                "reason_text": decision.reason_text,
                "prefix_text": decision.prefix,
                "core_title": core,
                "steps_done": sig.get("steps_done") or 0,
                "steps_total": sig.get("steps_total") or 0,
                "current_step_title": sig.get("current_step_title") or "",
                "steps_json": json.dumps(sig.get("steps") or [], ensure_ascii=False),
                "first_user_input": sig.get("first_user_input") or str((prev or {}).get("first_user_input") or ""),
                "last_user_input": sig.get("last_user_input") or str((prev or {}).get("last_user_input") or ""),
                "last_assistant_snippet": sig.get("last_assistant_snippet") or str((prev or {}).get("last_assistant_snippet") or ""),
                "last_error_text": err_text or sig.get("last_error_text") or "",
                "files_edited_in_turn": sig.get("files_edited_in_turn") or int((prev or {}).get("files_edited_in_turn") or 0),
                "user_turn_count": sig.get("user_turn_count") or int((prev or {}).get("user_turn_count") or 0),
                "transcript_mtime_ns": parsed["transcript_mtime_ns"],
                "transcript_size": parsed["transcript_size"],
                "transcript_offset": parsed["transcript_offset"],
            }
        )
        db.upsert_conversation(conv_id, fields)
        merged = {**(prev or {}), **fields}
        enqueue_title, reason, prio = _should_enqueue_title(merged, is_stop=True, now=now)
        if enqueue_title:
            db.enqueue_title_job(conv_id, reason, prio)
            should_spawn = True
        desired_full = format_native_title(decision.prefix, core)
        prev_synced = str((prev or {}).get("last_synced_full_title") or "")
        if title_sync_enabled and (
            not prev
            or str(prev.get("prefix_text") or "") != decision.prefix
            or not prev_synced
            or prev_synced != desired_full
        ):
            db.enqueue_outbox(conv_id, {"title": desired_full}, reason=f"stop:{decision.substate}")
            should_spawn = True
        if should_spawn:
            _spawn_worker(data_dir)
        # Strict contract: NEVER return 'continue' from Stop hook.
        return {}

    return {}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            print("{}")
            return 0
        out = _handle_event(payload)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception:
        # Fail-open so a broken hook never blocks the agent loop.
        print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
