#!/usr/bin/env python3
"""Detached singleton background worker for DeepSeek naming & ConversationService outbox flush."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workhub.conversation_sync import flush_outbox, has_ls_env, probe_env
from workhub.db import WorkHubDB, load_state_json
from workhub.deepseek_client import DEFAULT_THINKING_MODE, generate_core_title
from workhub.paths import resolve_data_dir
from workhub.state_machine import extract_lexical_tokens, format_native_title


def run_single_title_job(
    db: WorkHubDB,
    data_dir: Path,
    conv_id: str,
    *,
    force: bool = False,
    reason: str = "manual_regen",
) -> dict[str, Any]:
    row = db.get_conversation(conv_id)
    if not row:
        return {"ok": False, "error": "not_found"}
    if not force and int(row.get("core_title_locked") or 0):
        return {"ok": True, "skipped": True, "reason": "core_title_locked"}

    prefs = load_state_json(data_dir).get("work_hub_prefs", {})
    is_drift = (reason == "drift" and not force and str(row.get("core_title_source") or "") == "deepseek")
    steps_summary = ""
    try:
        steps_list = json.loads(row.get("steps_json") or "[]")
        if isinstance(steps_list, list) and steps_list:
            steps_summary = "\n".join(
                f"{'✓' if st.get('done') else '○'} {str(st.get('text') or '').strip()}"
                for st in steps_list[:6]
                if isinstance(st, dict) and str(st.get("text") or "").strip()
            )
    except Exception:
        steps_summary = ""
    res = generate_core_title(
        project_name=str(row.get("project_name") or ""),
        current_core_title=str(row.get("core_title") or ""),
        raw_title=str(row.get("observed_initial_title") or row.get("native_title_observed") or ""),
        first_user_input=str(row.get("first_user_input") or ""),
        last_user_input=str(row.get("last_user_input") or ""),
        last_assistant_snippet=str(row.get("last_assistant_snippet") or ""),
        current_step_title=str(row.get("current_step_title") or ""),
        steps_summary=steps_summary,
        is_drift_check=is_drift,
        base_url=str(prefs.get("deepseek_base_url") or "https://api.deepseek.com"),
        model=str(prefs.get("deepseek_model") or "deepseek-chat"),
        thinking_mode=str(prefs.get("deepseek_thinking_mode") or DEFAULT_THINKING_MODE),
    )

    now = time.time()
    tokens = extract_lexical_tokens(f"{row.get('first_user_input') or ''} {row.get('last_user_input') or ''} {row.get('current_step_title') or ''}")
    existing_core = str(row.get("core_title") or "").strip()
    new_core = str(res.get("core_title") or existing_core or "").strip()
    is_fallback = bool(res.get("fallback"))
    # Fallback must never overwrite an existing real core_title.
    if is_fallback and existing_core and existing_core not in ("新任务", "未命名任务"):
        return {**res, "skipped": True, "conversation_id": conv_id, "core_title": existing_core}
    changed = bool(res.get("changed")) and bool(new_core) and (new_core != existing_core)

    updates: dict[str, Any] = {
        "last_titled_turn_count": int(row.get("user_turn_count") or 0),
        "last_titled_at": now,
        "last_titled_tokens_json": json.dumps(tokens, ensure_ascii=False),
    }
    if not is_fallback and res.get("ok"):
        ai_summary = str(res.get("ai_summary") or "").strip()
        if ai_summary:
            updates["ai_summary"] = ai_summary
        if "ai_next_action" in res:
            updates["ai_next_action"] = str(res.get("ai_next_action") or "").strip()
    if changed:
        updates["core_title"] = new_core
        updates["core_title_source"] = str(res.get("source") or "heuristic")
        if force:
            updates["core_title_locked"] = 0
        db.upsert_conversation(conv_id, updates)
        if prefs.get("title_sync_enabled", True):
            latest = db.get_conversation(conv_id) or row
            full_title = format_native_title(str(latest.get("prefix_text") or ""), new_core)
            db.enqueue_outbox(conv_id, {"title": full_title}, expected_title=full_title, reason=f"title:{reason}")
    else:
        db.upsert_conversation(conv_id, updates)

    return {**res, "conversation_id": conv_id, "core_title": new_core}


def run_worker_loop(data_dir: Path, idle_exit_sec: float = 15.0) -> int:
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / "worker.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0

        db = WorkHubDB(data_dir)
        if has_ls_env():
            probe_env("hook", db, test_rpc=True)
            db.set_meta("env_probe_hook_ts", time.time())

        last_work_at = time.time()
        last_ds_call_at = 0.0
        while True:
            did_work = False

            time.sleep(0.2)

            if has_ls_env():
                ready = db.get_outbox_items(ready_only=True)
                if ready:
                    flush_outbox(db, include_delayed=False)
                    did_work = True

            job = db.claim_title_job()
            if job:
                gap = 0.5 - (time.time() - last_ds_call_at)
                if gap > 0:
                    time.sleep(gap)
                cid = job["conversation_id"]
                reason = str(job.get("reason") or "initial")
                res = run_single_title_job(db, data_dir, cid, force=(reason == "manual_regen"), reason=reason)
                last_ds_call_at = time.time()
                ok = bool(res.get("ok") or res.get("skipped"))
                db.finish_title_job(
                    cid,
                    ok=ok,
                    error=str(res.get("error") or ""),
                    cooldown_sec=0.0 if ok else 300.0,
                )
                did_work = True
                if has_ls_env():
                    flush_outbox(db, include_delayed=False)

            if did_work:
                last_work_at = time.time()
            elif time.time() - last_work_at >= idle_exit_sec:
                return 0
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def main() -> int:
    parser = argparse.ArgumentParser(description="Work Hub detached background worker")
    parser.add_argument("--data-dir", dest="data_dir", default=None)
    parser.add_argument("--idle-exit", type=float, default=None)
    args, _ = parser.parse_known_args()
    data_dir = resolve_data_dir(args.data_dir)
    idle = args.idle_exit if args.idle_exit is not None else float(os.environ.get("WORKHUB_WORKER_IDLE_SEC") or 15.0)
    return run_worker_loop(data_dir, idle_exit_sec=idle)


if __name__ == "__main__":
    raise SystemExit(main())
