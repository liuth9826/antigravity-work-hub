"""Unified multi-source conversation loader (LS RPC paginated + read-only local mirror)."""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from .conversation_sync import has_ls_env, list_all_conversations_rpc
from .db import WorkHubDB
from .paths import AGY_ANNOTATIONS_DIR, AGY_SUMMARIES_DB, BRAIN_DIR, CLI_BRAIN_DIR, PROJECTS_DIR
from .state_machine import (
    build_signals,
    classify_conversation,
    clean_core_title,
    detect_manual_native_edit,
    format_native_title,
    strip_workhub_prefix,
)
from .transcript_parser import parse_transcript_incremental

PBTXT_TITLE_RE = re.compile(r'title:"((?:\\.|[^"\\])*)"')
PBTXT_ARCHIVED_RE = re.compile(r"\barchived\s*:\s*(true|false)\b")
PBTXT_UNREAD_RE = re.compile(r"\bmarked_as_unread\s*:\s*(true|false)\b")
PBTXT_VIEW_TIME_RE = re.compile(r"last_user_view_time\s*:\s*\{\s*seconds\s*:\s*(\d+)")


def load_project_names() -> dict[str, str]:
    mapping: dict[str, str] = {
        "outside-of-project": "独立对话",
        "": "独立对话",
        "default-cli-project": "CLI Project",
    }
    if not PROJECTS_DIR.is_dir():
        return mapping
    for p in PROJECTS_DIR.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
            pid = str(d.get("id") or p.stem).strip()
            name = str(d.get("name") or pid).strip()
            if pid and name:
                mapping[pid] = name
        except Exception:
            continue
    return mapping


def _parse_iso_or_sql_ts(raw: Any) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip()
    if not s or s.startswith("0001-"):
        return 0.0
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T")).timestamp()
    except Exception:
        return 0.0


def _unescape_pbtxt(val: str) -> str:
    try:
        return json.loads(f'"{val}"')
    except Exception:
        return val.replace('\\"', '"').replace("\\\\", "\\")


def _read_pbtxt_annotation(conv_id: str) -> dict[str, Any]:
    path = AGY_ANNOTATIONS_DIR / f"{conv_id}.pbtxt"
    if not path.is_file():
        return {}
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    out: dict[str, Any] = {}
    tm = PBTXT_TITLE_RE.search(txt)
    if tm:
        out["title"] = _unescape_pbtxt(tm.group(1))
    am = PBTXT_ARCHIVED_RE.search(txt)
    if am:
        out["archived"] = am.group(1) == "true"
    um = PBTXT_UNREAD_RE.search(txt)
    if um:
        out["marked_as_unread"] = um.group(1) == "true"
    vm = PBTXT_VIEW_TIME_RE.search(txt)
    if vm:
        out["last_user_view_at"] = float(vm.group(1))
    return out


def _read_summaries_db_ro() -> tuple[dict[str, dict[str, Any]], dict[str, int], dict[str, str], set[str]]:
    """Strictly read-only snapshot from Antigravity's conversation_summaries.db."""
    rows_map: dict[str, dict[str, Any]] = {}
    child_running_by_parent: dict[str, int] = {}
    fts_projects: dict[str, str] = {}
    fts_active_ids: set[str] = set()
    if not AGY_SUMMARIES_DB.is_file():
        return rows_map, child_running_by_parent, fts_projects, fts_active_ids
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{AGY_SUMMARIES_DB}?mode=ro", uri=True, timeout=2.0)
        con.row_factory = sqlite3.Row
        try:
            for fr in con.execute(
                "SELECT conversation_id, project, archived FROM conversations_fts WHERE chunk_index = -1"
            ):
                cid = str(fr["conversation_id"] or "")
                proj = str(fr["project"] or "").strip()
                if cid and proj:
                    fts_projects[cid] = proj
                if cid and int(fr["archived"] or 0) == 0:
                    fts_active_ids.add(cid)
        except Exception:
            pass

        for r in con.execute(
            "SELECT conversation_id, title, preview, step_count, last_modified_time, "
            "workspace_uris, status, project_id, parent_conversation_id, nesting_depth, "
            "not_fully_idle, killed, last_user_input_time, app_data_dir "
            "FROM conversation_summaries"
        ):
            d = dict(r)
            cid = str(d.get("conversation_id") or "")
            if not cid:
                continue
            parent = str(d.get("parent_conversation_id") or "").strip()
            depth = int(d.get("nesting_depth") or 0)
            if parent or depth > 0:
                is_run = str(d.get("status") or "").endswith("RUNNING") or int(d.get("not_fully_idle") or 0) == 1
                if parent and is_run:
                    child_running_by_parent[parent] = child_running_by_parent.get(parent, 0) + 1
                continue
            rows_map[cid] = d
    except Exception:
        return rows_map, child_running_by_parent, fts_projects, fts_active_ids
    finally:
        if con is not None:
            con.close()
    return rows_map, child_running_by_parent, fts_projects, fts_active_ids


def _locate_transcript(conv_id: str, app_data_dir: str = "") -> Path:
    if app_data_dir == "antigravity-cli":
        cli_p = CLI_BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        if cli_p.is_file():
            return cli_p
    p = BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if p.is_file():
        return p
    return CLI_BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl"


def _doc_links_by_conv(doc_items: list[dict[str, Any]]) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    for item in doc_items:
        key = str(item.get("key") or "")
        if not key:
            continue
        cids = item.get("conversationIds") or ([item["conversationId"]] if item.get("conversationId") else [])
        for cid in cids:
            if not cid:
                continue
            lst = mapping.setdefault(cid, [])
            if key not in lst:
                lst.append(key)
    return mapping


def sync_conversations_snapshot(
    db: WorkHubDB,
    doc_items: list[dict[str, Any]] | None = None,
    *,
    include_archived: bool = False,
    allow_rpc: bool = True,
) -> list[dict[str, Any]]:
    """Cold/warm multi-source sync into workhub.db.

    Safety invariant: NEVER auto-enqueues existing historical conversations into
    sync_outbox or title_jobs during scanning!
    """
    project_names = load_project_names()
    summaries_map, child_running, fts_projects, fts_active_ids = _read_summaries_db_ro()
    doc_map = _doc_links_by_conv(doc_items or [])

    rpc_convs: dict[str, dict[str, Any]] = {}
    if allow_rpc and has_ls_env():
        ok, batch = list_all_conversations_rpc(include_archived=include_archived)
        if ok:
            for c in batch:
                cid = str(c.get("id") or "")
                meta = c.get("metadata") or {}
                if not cid or meta.get("parentConversationId"):
                    continue
                rpc_convs[cid] = c

    existing_rows = {r["conversation_id"]: r for r in db.list_conversations(include_archived=True)}
    all_ids = set(summaries_map.keys()) | set(rpc_convs.keys())
    if include_archived:
        all_ids |= set(existing_rows.keys())

    now = time.time()
    for cid in all_ids:
        srow = summaries_map.get(cid) or {}
        rrow = rpc_convs.get(cid) or {}
        app_dir = str(srow.get("app_data_dir") or "antigravity")
        prev = existing_rows.get(cid)
        # Hide stale/archived summaries missing from FTS active set (keep recent hook-active sessions!).
        if not include_archived and not rrow and fts_active_ids and cid not in fts_active_ids:
            recent_hook = bool(prev and (now - float(prev.get("last_hook_at") or 0.0) < 3600))
            if not recent_hook:
                if prev and not prev.get("local_archived"):
                    db.upsert_conversation(cid, {"archived": 1, "bucket": "archivable", "substate": "archived", "prefix_text": ""})
                continue

        ann_pb = _read_pbtxt_annotation(cid)
        rmeta = rrow.get("metadata") or {}
        rann = rrow.get("annotations") or {}
        rstate = rrow.get("state") or {}

        # Resolve project name cleanly.
        project_id = str(rmeta.get("projectId") or srow.get("project_id") or (prev or {}).get("project_id") or "outside-of-project")
        project_name = project_names.get(project_id) or fts_projects.get(cid) or (
            "独立对话" if project_id in ("outside-of-project", "") else project_id[:8]
        )

        # Resolve workspace path (first URI stripped of file://).
        ws_path = str((prev or {}).get("workspace_path") or "")
        if not ws_path and srow.get("workspace_uris"):
            try:
                uris = json.loads(srow["workspace_uris"])
                if isinstance(uris, list) and uris:
                    ws_path = str(uris[0]).replace("file://", "")
            except Exception:
                pass

        archived = bool(
            rann.get("archived")
            if "archived" in rann
            else ann_pb.get("archived", False)
        )
        if not include_archived and archived and not (prev and prev.get("local_archived")):
            if prev:
                db.upsert_conversation(cid, {"archived": 1, "bucket": "archivable", "substate": "archived", "prefix_text": ""})
            continue

        live_title = str(
            rann.get("title")
            or ann_pb.get("title")
            or srow.get("title")
            or rstate.get("summary")
            or srow.get("preview")
            or ""
        ).strip()

        last_mod_ts = max(
            _parse_iso_or_sql_ts(rstate.get("updateTime")),
            _parse_iso_or_sql_ts(srow.get("last_modified_time")),
            float((prev or {}).get("last_activity_at") or 0.0),
        )
        last_view_ts = max(
            float(ann_pb.get("last_user_view_at") or 0.0),
            float((prev or {}).get("last_user_view_at") or 0.0),
        )
        marked_unread = 1 if ann_pb.get("marked_as_unread") else 0

        # Parse transcript incrementally.
        tr_path = _locate_transcript(cid, app_dir)
        parsed = parse_transcript_incremental(tr_path, prev)
        sig = parsed["signals"]
        last_mod_ts = max(last_mod_ts, float(sig.get("last_ts") or 0.0))

        # Running state from RPC or summaries DB.
        rpc_run = str(rstate.get("runState") or "") == "RUN_STATE_RUNNING"
        db_run = str(srow.get("status") or "").endswith("RUNNING")
        not_fully_idle = int(srow.get("not_fully_idle") or 0) == 1
        hook_is_run = bool((prev or {}).get("is_running")) and (now - float((prev or {}).get("last_hook_at") or 0.0) < 900)
        is_running = 1 if (rpc_run or db_run or hook_is_run) else 0
        fully_idle = 0 if (not_fully_idle or rpc_run or db_run) else 1
        if prev and int(prev.get("fully_idle", 1)) == 0 and (now - float(prev.get("last_hook_at") or 0.0) < 600):
            fully_idle = 0

        observed_init = str((prev or {}).get("observed_initial_title") or live_title)
        last_synced = str((prev or {}).get("last_synced_full_title") or "")
        core_title = str((prev or {}).get("core_title") or "")
        core_source = str((prev or {}).get("core_title_source") or "none")
        core_locked = int((prev or {}).get("core_title_locked") or 0)

        if not core_title:
            base_cand = strip_workhub_prefix(live_title) or sig.get("first_user_input") or "未命名任务"
            core_title = clean_core_title(base_cand, project_name=project_name, max_width=24)
            core_source = "antigravity_auto" if live_title else "none"
        elif not core_locked and live_title:
            edited, new_core = detect_manual_native_edit(
                live_title=live_title,
                observed_initial_title=observed_init,
                last_synced_full_title=last_synced,
                current_core_title=core_title,
            )
            if edited and new_core:
                core_title = new_core
                core_source = "user_native"
                core_locked = 1

        # Linked docs (merge hook-recorded docs + brain/<cid> docs).
        prev_docs: list[str] = []
        if prev:
            try:
                prev_docs = json.loads(prev.get("linked_doc_keys_json") or "[]")
            except Exception:
                prev_docs = []
        linked_docs = list(dict.fromkeys([*prev_docs, *doc_map.get(cid, [])]))

        pinned = int(rann.get("pinned")) if "pinned" in rann else int((prev or {}).get("pinned") or 0)
        starred = int(rann.get("starred")) if "starred" in rann else int((prev or {}).get("starred") or 0)
        sub_run = child_running.get(cid, 0)

        # Preserve hook-captured pending_tool unless transcript cleared it.
        pending_tool = sig.get("pending_tool") or ""
        pending_since = float(sig.get("pending_tool_since") or 0.0)
        if not pending_tool and prev and prev.get("pending_tool") and float(prev.get("last_hook_at") or 0.0) >= last_mod_ts - 5:
            pending_tool = str(prev["pending_tool"])
            pending_since = float(prev.get("pending_tool_since") or 0.0)

        decision = classify_conversation(
            build_signals(
                archived=archived,
                local_archived=(prev or {}).get("local_archived"),
                manual_bucket=(prev or {}).get("manual_bucket"),
                pending_tool=pending_tool,
                pending_tool_since=pending_since,
                termination_reason=(prev or {}).get("termination_reason") or "",
                last_step_status=sig.get("last_step_status") or "",
                last_error_text=sig.get("last_error_text") or (prev or {}).get("last_error_text") or "",
                is_running=is_running,
                fully_idle=fully_idle,
                steps_done=sig.get("steps_done") or 0,
                steps_total=sig.get("steps_total") or 0,
                last_activity_at=last_mod_ts,
                last_hook_at=(prev or {}).get("last_hook_at") or 0.0,
                last_user_view_at=last_view_ts,
                user_acked_at=(prev or {}).get("user_acked_at") or 0.0,
                files_edited_in_turn=sig.get("files_edited_in_turn") or 0,
                linked_docs_count=len(linked_docs),
                user_turn_count=sig.get("user_turn_count") or 0,
                last_assistant_snippet=sig.get("last_assistant_snippet") or "",
                marked_as_unread=marked_unread,
                subagent_running_count=sub_run,
            ),
            now_ts=now,
        )

        # Avoid rewriting unchanged rows unnecessarily (fast warm refresh!).
        unchanged = bool(
            prev
            and not parsed["changed"]
            and prev.get("bucket") == decision.bucket
            and prev.get("prefix_text") == decision.prefix
            and prev.get("project_name") == project_name
            and int(prev.get("archived") or 0) == (1 if archived else 0)
            and int(prev.get("pinned") or 0) == pinned
            and int(prev.get("is_running") or 0) == is_running
            and int(prev.get("subagent_running_count") or 0) == sub_run
            and prev.get("native_title_observed") == live_title
            and prev.get("linked_doc_keys_json") == json.dumps(linked_docs, ensure_ascii=False)
        )
        if unchanged:
            continue

        db.upsert_conversation(
            cid,
            {
                "project_id": project_id,
                "project_name": project_name,
                "workspace_path": ws_path,
                "bucket": decision.bucket,
                "substate": decision.substate,
                "reason_text": decision.reason_text,
                "pending_tool": pending_tool,
                "pending_tool_since": pending_since,
                "is_running": is_running,
                "fully_idle": fully_idle,
                "steps_done": sig.get("steps_done") or 0,
                "steps_total": sig.get("steps_total") or 0,
                "current_step_title": sig.get("current_step_title") or "",
                "steps_json": json.dumps(sig.get("steps") or [], ensure_ascii=False),
                "prefix_text": decision.prefix,
                "core_title": core_title,
                "core_title_source": core_source,
                "core_title_locked": core_locked,
                "observed_initial_title": observed_init,
                "native_title_observed": live_title,
                "user_turn_count": sig.get("user_turn_count") or 0,
                "transcript_path": str(tr_path) if tr_path.is_file() else "",
                "transcript_mtime_ns": parsed["transcript_mtime_ns"],
                "transcript_size": parsed["transcript_size"],
                "transcript_offset": parsed["transcript_offset"],
                "first_user_input": sig.get("first_user_input") or "",
                "last_user_input": sig.get("last_user_input") or "",
                "last_assistant_snippet": sig.get("last_assistant_snippet") or "",
                "last_error_text": sig.get("last_error_text") or "",
                "files_edited_in_turn": sig.get("files_edited_in_turn") or 0,
                "linked_doc_keys_json": json.dumps(linked_docs, ensure_ascii=False),
                "subagent_running_count": sub_run,
                "last_activity_at": last_mod_ts,
                "last_user_view_at": last_view_ts,
                "marked_as_unread": marked_unread,
                "pinned": pinned,
                "starred": starred,
                "archived": 1 if archived else 0,
                "updated_at": now,
            },
        )

    return db.list_conversations(include_archived=include_archived)


def format_task_for_ui(row: dict[str, Any], docs_by_key: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    now = time.time()
    last_ts = float(row.get("last_activity_at") or 0.0)
    age_sec = max(0.0, now - last_ts) if last_ts > 0 else 0.0
    if age_sec < 60:
        time_label = "刚刚"
    elif age_sec < 3600:
        time_label = f"{int(age_sec // 60)}m 前"
    elif age_sec < 86400:
        time_label = f"{int(age_sec // 3600)}h 前"
    else:
        time_label = f"{int(age_sec // 86400)}d 前"

    try:
        steps = json.loads(row.get("steps_json") or "[]")
    except Exception:
        steps = []
    try:
        doc_keys = json.loads(row.get("linked_doc_keys_json") or "[]")
    except Exception:
        doc_keys = []

    linked_docs = []
    for k in doc_keys:
        if docs_by_key and k in docs_by_key:
            d = docs_by_key[k]
            linked_docs.append({"key": k, "title": d["title"], "filename": d["filename"], "ext": d["ext"], "category": d["category"]})
        else:
            linked_docs.append({"key": k, "title": k, "filename": k, "ext": "", "category": "doc"})

    prefix = str(row.get("prefix_text") or "")
    core = str(row.get("core_title") or "未命名任务")
    return {
        "conversationId": row["conversation_id"],
        "shortId": row["conversation_id"][:8],
        "projectId": row.get("project_id") or "outside-of-project",
        "projectName": row.get("project_name") or "独立对话",
        "bucket": row.get("bucket") or "review",
        "substate": row.get("substate") or "done",
        "manualBucket": row.get("manual_bucket"),
        "reasonText": row.get("reason_text") or "",
        "prefix": prefix,
        "coreTitle": core,
        "fullTitle": format_native_title(prefix, core),
        "rawTitle": row.get("observed_initial_title") or row.get("native_title_observed") or core,
        "coreTitleSource": row.get("core_title_source") or "none",
        "coreTitleLocked": bool(row.get("core_title_locked")),
        "stepsDone": int(row.get("steps_done") or 0),
        "stepsTotal": int(row.get("steps_total") or 0),
        "currentStepTitle": row.get("current_step_title") or "",
        "steps": steps,
        "lastUserInput": row.get("last_user_input") or "",
        "lastAssistantSnippet": row.get("last_assistant_snippet") or "",
        "lastErrorText": row.get("last_error_text") or "",
        "aiSummary": str(row.get("ai_summary") or ""),
        "aiNextAction": str(row.get("ai_next_action") or ""),
        "linkedDocs": linked_docs,
        "subagentRunningCount": int(row.get("subagent_running_count") or 0),
        "isRunning": bool(row.get("is_running")),
        "pinned": bool(row.get("pinned")),
        "starred": bool(row.get("starred")),
        "archived": bool(row.get("archived") or row.get("local_archived")),
        "localNote": row.get("local_note") or "",
        "snoozedUntil": float(row.get("snoozed_until") or 0.0),
        "lastActivityAt": last_ts,
        "timeLabel": time_label,
    }
