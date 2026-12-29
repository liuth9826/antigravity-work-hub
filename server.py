#!/usr/bin/env python3
"""Work Hub MCP App server."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

import mcp.types as types
from mcp.server.fastmcp import FastMCP

from workhub.conv_source import format_task_for_ui, sync_conversations_snapshot
from workhub.conversation_sync import apply_patch, flush_outbox, get_sync_mode, probe_env
from workhub.db import WorkHubDB, load_state_json, update_state_json
from workhub.deepseek_client import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    DEFAULT_THINKING_MODE,
    THINKING_MODES,
    get_llm_status,
    test_llm_connection,
)
from workhub.docs_service import DocsService
from workhub.paths import PLUGIN_ROOT, VENDOR_TAILWIND_PATH, resolve_data_dir
from workhub.state_machine import clean_core_title, format_native_title, prefix_for_bucket

APP_URI = "ui://roadmap-hub/app.html"

DATA_DIR = resolve_data_dir()
DB = WorkHubDB(DATA_DIR)
DOCS = DocsService(DATA_DIR, DB)

mcp = FastMCP("roadmap-hub")

PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Work Hub", "hideFloatingComposer": True},
            {"type": "global", "title": "Work Hub"},
        ]
    },
}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}


def _build_llm_info(prefs: dict[str, Any] | None = None) -> dict[str, Any]:
    if prefs is None:
        prefs = load_state_json(DATA_DIR).get("work_hub_prefs", {})
    base_url = str(prefs.get("deepseek_base_url") or DEFAULT_BASE_URL)
    model = str(prefs.get("deepseek_model") or DEFAULT_MODEL)
    thinking_mode = str(prefs.get("deepseek_thinking_mode") or DEFAULT_THINKING_MODE)
    return get_llm_status(base_url=base_url, model=model, thinking_mode=thinking_mode)


def _build_inbox_payload(include_archived: bool = False, refresh: bool = True) -> dict[str, Any]:
    docs_data = DOCS.discover_docs(include_hidden=True)
    docs_by_key = {x["key"]: x for x in docs_data["items"]}
    if refresh:
        rows = sync_conversations_snapshot(DB, docs_data["items"], include_archived=include_archived)
    else:
        rows = DB.list_conversations(include_archived=include_archived)

    tasks = [format_task_for_ui(r, docs_by_key) for r in rows]
    active = [t for t in tasks if not t["archived"]]
    projects_count: dict[str, int] = {}
    for t in active:
        pn = t["projectName"]
        projects_count[pn] = projects_count.get(pn, 0) + 1

    counts = {
        "needs_you": sum(1 for t in active if t["bucket"] == "needs_you"),
        "in_progress": sum(1 for t in active if t["bucket"] == "in_progress"),
        "review": sum(1 for t in active if t["bucket"] == "review"),
        "archivable": sum(1 for t in active if t["bucket"] == "archivable"),
        "archived": sum(1 for t in tasks if t["archived"]),
        "total_active": len(active),
    }
    prefs = load_state_json(DATA_DIR).get("work_hub_prefs", {})
    llm = _build_llm_info(prefs)
    return {
        "tasks": tasks,
        "counts": counts,
        "projects": [{"name": k, "count": v} for k, v in sorted(projects_count.items(), key=lambda kv: (-kv[1], kv[0]))],
        "sync": get_sync_mode(DB),
        "deepseek": llm,
        "llm": llm,
        "prefs": prefs,
    }


def _docs_summary_markdown(data: dict[str, Any]) -> str:
    stats = data["stats"]
    visible_items = [x for x in data["items"] if not x["isHidden"]]
    lines = [
        f"共发现 **{stats['visibleCount']} 份活跃文档**（{stats['totalFiles']} 个文件版本；"
        f"Roadmap {stats['roadmapCount']} · 文档 {stats['docCount']} · 沉淀提案 {stats['learningCount']}；"
        f"HTML {stats['htmlCount']} / MD {stats['mdCount']}；已归档 Roadmap {stats['archivedCount']}）：",
    ]
    for cat_key, heading in (("roadmap", "Roadmap 看板"), ("doc", "生成文档与图表"), ("learning", "沉淀提案（/learn）")):
        group = [x for x in visible_items if x["category"] == cat_key]
        if not group:
            continue
        lines.append("")
        lines.append(f"### {heading} ({len(group)})")
        for item in group:
            pin = "📌 " if item["isPinned"] else ""
            arch = " [已归档]" if item["isArchived"] else ""
            uc = item.get("uniqueVersionCount", item["versionCount"])
            ver = f", {uc} 版" if uc > 1 else ""
            lines.append(f"- {pin}**{item['title']}** (`{item['filename']}`{ver}, {item['latestSourceLabel']}, 更新 {item['mtimeText']}){arch}\n  - `{item['latestPath']}`")
    return "\n".join(lines)


def _inbox_summary_markdown(payload: dict[str, Any]) -> str:
    c = payload["counts"]
    lines = [
        f"Work Hub 任务收件箱：活跃 **{c['total_active']}** 条 "
        f"（◆ 待我处理 {c['needs_you']} · ● 进行中 {c['in_progress']} · ◎ 待验收 {c['review']} · ○ 可归档 {c['archivable']}）",
    ]
    for bucket, heading in (
        ("needs_you", "◆ 待我处理"),
        ("in_progress", "● 进行中"),
        ("review", "◎ 待验收"),
    ):
        group = [t for t in payload["tasks"] if not t["archived"] and t["bucket"] == bucket][:12]
        if not group:
            continue
        lines.append("")
        lines.append(f"### {heading} ({len(group)})")
        for t in group:
            pin = "📌 " if t["pinned"] else ""
            lines.append(f"- {pin}**{t['fullTitle']}** (`{t['projectName']}` · `{t['shortId']}` · {t['timeLabel']}) — {t['reasonText']}")
    return "\n".join(lines)


@mcp.resource(
    APP_URI,
    name="Work Hub",
    mime_type="text/html;profile=mcp-app",
    meta={
        "ui": {
            "prefersBorder": False,
            "csp": {
                "resourceDomains": ["https://www.gstatic.com"],
            },
        }
    },
)
def roadmap_hub_html() -> str:
    html_override = os.environ.get("ROADMAP_HUB_APP_HTML")
    html_path = Path(html_override) if html_override else (PLUGIN_ROOT / "ui" / "dist" / "app.html")
    if not html_path.exists():
        return "<!doctype html><html><body><h3>Work Hub UI not built yet.</h3></body></html>"
    return html_path.read_text(encoding="utf-8")


@mcp.tool(
    name="open_roadmap_hub",
    title="打开 Work Hub",
    description="在侧栏或全屏视图中打开 Work Hub（任务收件箱 + 极速 Roadmaps & 文档中心）。不传 initial_key 默认打开任务收件箱。",
    meta=PANE_META,
)
def open_roadmap_hub(initial_key: str | None = None, initial_view: str | None = None) -> types.CallToolResult:
    view = initial_view or ("docs" if initial_key else "inbox")
    docs_data = DOCS.discover_docs(include_hidden=True)
    # Keep initial payload compact (well below 1 MiB trajectory cap).
    slim_docs = {
        **docs_data,
        "items": [
            {k: v for k, v in item.items() if k != "versions"}
            for item in docs_data["items"]
        ],
    }
    inbox = _build_inbox_payload(include_archived=False, refresh=True)
    slim_inbox = {
        "counts": inbox["counts"],
        "projects": inbox["projects"],
        "sync": inbox["sync"],
        "deepseek": inbox["deepseek"],
        "llm": inbox["llm"],
        "prefs": inbox["prefs"],
        "tasks": inbox["tasks"][:40],
    }
    payload: dict[str, Any] = {
        "initialView": view,
        "initialKey": initial_key.lower().strip() if initial_key else None,
        "docs": slim_docs,
        "inbox": slim_inbox,
    }
    text = _docs_summary_markdown(docs_data) if view == "docs" else _inbox_summary_markdown(inbox)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structuredContent=payload,
    )


@mcp.tool(
    name="list_work_tasks",
    title="列出任务收件箱",
    description="汇总当前所有活跃 Antigravity 对话的状态分类（待我处理 / 进行中 / 待验收 / 可归档）、进度与卡点摘要。",
)
def list_work_tasks(bucket: str | None = None, project: str | None = None, include_archived: bool = False) -> types.CallToolResult:
    payload = _build_inbox_payload(include_archived=include_archived, refresh=True)
    tasks = payload["tasks"]
    if bucket:
        tasks = [t for t in tasks if t["bucket"] == bucket]
    if project:
        tasks = [t for t in tasks if t["projectName"].lower() == project.lower()]
    filtered = {**payload, "tasks": tasks}
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=_inbox_summary_markdown(filtered))],
        structuredContent=filtered,
    )


@mcp.tool(
    name="list_roadmaps",
    title="列出所有 Roadmap 与生成文档",
    description="扫描 ~/roadmaps/ 与反重力历史会话，返回所有 Roadmap、Markdown 文档/报告、HTML 交互图与 /learn 沉淀提案。",
)
def list_roadmaps(include_hidden: bool = False, category: str | None = None) -> types.CallToolResult:
    data = DOCS.discover_docs(include_hidden=include_hidden, category=category)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=_docs_summary_markdown(data))],
        structuredContent=data,
    )


@mcp.tool(
    name="sync_roadmaps_to_archive",
    title="同步最新 Roadmap 到归档目录",
    description="将每个 Roadmap 的最新版本增量复制归档到 ~/roadmaps/ 并更新 manifest.json。",
)
def sync_roadmaps_to_archive() -> types.CallToolResult:
    res = DOCS.sync_archive()
    msg = (
        f"已同步至 `{res['archiveDir']}`：新增/更新 {len(res['copied'])} 份，"
        f"跳过 {len(res['skipped'])} 份（总计 {res['total']} 份独立 Roadmap）。"
    )
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=msg)],
        structuredContent=res,
    )


# ---------------- App-only tools (0 model overhead) ----------------


@mcp.tool(name="app_health", meta=APP_ONLY_META)
def app_health() -> dict[str, Any]:
    llm = _build_llm_info()
    return {
        "ok": True,
        "sync": get_sync_mode(DB),
        "deepseek": llm,
        "llm": llm,
        "vendorTailwindReady": VENDOR_TAILWIND_PATH.is_file(),
        "dataDir": str(DATA_DIR),
    }


@mcp.tool(name="app_test_llm", meta=APP_ONLY_META)
def app_test_llm(
    base_url: str | None = None,
    model: str | None = None,
    thinking_mode: str | None = None,
) -> dict[str, Any]:
    prefs = load_state_json(DATA_DIR).get("work_hub_prefs", {})
    url = (base_url if base_url is not None else str(prefs.get("deepseek_base_url") or DEFAULT_BASE_URL)).strip()
    mdl = (model if model is not None else str(prefs.get("deepseek_model") or DEFAULT_MODEL)).strip()
    tm = (thinking_mode if thinking_mode is not None else str(prefs.get("deepseek_thinking_mode") or DEFAULT_THINKING_MODE)).strip()
    return test_llm_connection(base_url=url, model=mdl, thinking_mode=tm)


@mcp.tool(name="app_get_vendor_asset", meta=APP_ONLY_META)
def app_get_vendor_asset(name: str = "tailwindcss") -> dict[str, Any]:
    if name != "tailwindcss":
        return {"ok": False, "error": f"unknown asset: {name}"}
    if not VENDOR_TAILWIND_PATH.is_file():
        return {"ok": False, "error": "tailwindcss.min.js not cached locally"}
    return {
        "ok": True,
        "name": name,
        "content": VENDOR_TAILWIND_PATH.read_text(encoding="utf-8", errors="replace"),
    }


@mcp.tool(name="app_list_roadmaps", meta=APP_ONLY_META)
def app_list_roadmaps(include_hidden: bool = True) -> dict[str, Any]:
    return DOCS.discover_docs(include_hidden=include_hidden)


@mcp.tool(name="app_get_roadmap", meta=APP_ONLY_META)
def app_get_roadmap(path: str, key: str | None = None) -> dict[str, Any]:
    return DOCS.get_doc_content(path=path, key=key)


@mcp.tool(name="app_search_docs", meta=APP_ONLY_META)
def app_search_docs(query: str, category: str | None = None, limit: int = 30) -> dict[str, Any]:
    return DOCS.search_docs(query=query, category=category, limit=limit)


@mcp.tool(name="app_set_storage", meta=APP_ONLY_META)
def app_set_storage(
    roadmap_key: str,
    op: str,
    storage_key: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    rk = roadmap_key.lower().strip()
    if not rk:
        return {"ok": False, "error": "empty roadmap_key"}

    def _mutate(state: dict[str, Any]) -> dict[str, Any]:
        bucket = state.setdefault("storage", {}).setdefault(rk, {})
        if not isinstance(bucket, dict):
            bucket = {}
            state["storage"][rk] = bucket
        if op == "set" and storage_key is not None:
            if value is None:
                stored = ""
            elif isinstance(value, str):
                stored = value
            else:
                stored = json.dumps(value, ensure_ascii=False)
            bucket[storage_key] = stored
        elif op == "remove" and storage_key is not None:
            bucket.pop(storage_key, None)
        elif op == "clear":
            state["storage"][rk] = {}
        else:
            return {"ok": False, "error": f"unsupported op: {op}"}
        return {"ok": True, "count": len(state["storage"].get(rk, {}))}

    _, res = update_state_json(DATA_DIR, _mutate)
    return res


@mcp.tool(name="app_update_prefs", meta=APP_ONLY_META)
def app_update_prefs(
    action: str,
    key: str | None = None,
    dir_path: str | None = None,
    prefs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    def _mutate(state: dict[str, Any]) -> dict[str, Any]:
        if action == "toggle_pin" and key:
            k = key.lower().strip()
            pins = [x for x in state.get("pinned", []) if x != k]
            if k not in state.get("pinned", []):
                pins.append(k)
            state["pinned"] = pins
        elif action == "toggle_hide" and key:
            k = key.lower().strip()
            hidden = [x for x in state.get("hidden", []) if x != k]
            if k not in state.get("hidden", []):
                hidden.append(k)
            state["hidden"] = hidden
        elif action == "add_dir" and dir_path:
            p = str(Path(os.path.expanduser(dir_path.strip())).resolve(strict=False))
            if not Path(p).exists() or not Path(p).is_dir():
                return {"ok": False, "error": f"目录不存在：{p}"}
            extras = state.get("extra_dirs", [])
            if p not in extras:
                extras.append(p)
            state["extra_dirs"] = extras
        elif action == "remove_dir" and dir_path:
            p = str(Path(os.path.expanduser(dir_path.strip())).resolve(strict=False))
            state["extra_dirs"] = [x for x in state.get("extra_dirs", []) if x != p and x != dir_path.strip()]
        elif action == "set_work_hub_prefs" and isinstance(prefs, dict):
            cur = state.setdefault("work_hub_prefs", {})
            for k in (
                "default_view",
                "default_layout",
                "title_sync_enabled",
                "deepseek_base_url",
                "deepseek_model",
                "deepseek_thinking_mode",
                "archivable_after_hours",
            ):
                if k not in prefs:
                    continue
                val = prefs[k]
                if k == "deepseek_base_url":
                    s_url = str(val or "").strip()
                    if not s_url.startswith(("http://", "https://")):
                        return {"ok": False, "error": "API Base URL 必须以 http:// 或 https:// 开头"}
                    cur[k] = s_url
                elif k == "deepseek_model":
                    s_mdl = str(val or "").strip()
                    if not s_mdl:
                        return {"ok": False, "error": "模型 ID 不能为空"}
                    cur[k] = s_mdl
                elif k == "deepseek_thinking_mode":
                    s_tm = str(val or "").strip().lower()
                    if s_tm not in THINKING_MODES:
                        return {"ok": False, "error": "思考模式仅支持 max / high / auto / disabled"}
                    cur[k] = s_tm
                else:
                    cur[k] = val
        else:
            return {"ok": False, "error": f"unknown action: {action}"}
        return {"ok": True}

    updated_state, res = update_state_json(DATA_DIR, _mutate)
    if not res.get("ok"):
        return res
    saved_prefs = updated_state.get("work_hub_prefs", {})
    llm = _build_llm_info(saved_prefs)
    return {
        "ok": True,
        "prefs": saved_prefs,
        "deepseek": llm,
        "llm": llm,
        "data": DOCS.discover_docs(include_hidden=True),
    }


@mcp.tool(name="app_sync_archive", meta=APP_ONLY_META)
def app_sync_archive() -> dict[str, Any]:
    res = DOCS.sync_archive()
    return {"sync": res, "data": DOCS.discover_docs(include_hidden=True)}


@mcp.tool(name="app_list_tasks", meta=APP_ONLY_META)
def app_list_tasks(include_archived: bool = False, refresh: bool = True) -> dict[str, Any]:
    return _build_inbox_payload(include_archived=include_archived, refresh=refresh)


@mcp.tool(name="app_get_task_detail", meta=APP_ONLY_META)
def app_get_task_detail(conversation_id: str) -> dict[str, Any]:
    row = DB.get_conversation(conversation_id)
    if not row:
        return {"ok": False, "error": "会话不存在"}
    docs_data = DOCS.discover_docs(include_hidden=True)
    docs_by_key = {x["key"]: x for x in docs_data["items"]}
    return {"ok": True, "task": format_task_for_ui(row, docs_by_key), "sync": get_sync_mode(DB)}


def _apply_single_task_action(
    cid: str,
    action: str,
    *,
    core_title: str | None = None,
    bucket: str | None = None,
    note: str | None = None,
    locked: bool | None = None,
) -> dict[str, Any]:
    row = DB.get_conversation(cid)
    if not row:
        return {"ok": False, "error": "会话不存在"}
    now = time.time()
    updates: dict[str, Any] = {}
    patch: dict[str, Any] = {}

    if action == "set_title" and core_title is not None:
        cleaned = clean_core_title(core_title, project_name="", max_width=26)
        updates.update({"core_title": cleaned, "core_title_source": "user_ui", "core_title_locked": 1})
        patch["title"] = format_native_title(row.get("prefix_text") or "", cleaned)
    elif action == "toggle_lock":
        new_lock = (0 if row.get("core_title_locked") else 1) if locked is None else (1 if locked else 0)
        updates["core_title_locked"] = new_lock
    elif action == "set_bucket" and bucket in ("needs_you", "in_progress", "review", "archivable"):
        updates["manual_bucket"] = bucket
        updates["bucket"] = bucket
        new_prefix = prefix_for_bucket(bucket)
        updates["prefix_text"] = new_prefix
        patch["title"] = format_native_title(new_prefix, row.get("core_title") or "")
    elif action == "clear_manual_bucket":
        updates["manual_bucket"] = None
    elif action == "ack":
        updates["user_acked_at"] = now
        updates["bucket"] = "archivable"
        updates["prefix_text"] = ""
        patch["title"] = str(row.get("core_title") or "")
    elif action == "toggle_pin":
        new_pin = 0 if row.get("pinned") else 1
        updates["pinned"] = new_pin
        patch["pinned"] = bool(new_pin)
    elif action == "pin":
        updates["pinned"] = 1
        patch["pinned"] = True
    elif action == "archive":
        updates["local_archived"] = 1
        updates["archived"] = 1
        patch["archived"] = True
    elif action == "unarchive":
        updates["local_archived"] = 0
        updates["archived"] = 0
        patch["archived"] = False
    elif action == "set_note" and note is not None:
        updates["local_note"] = str(note)[:500]
    elif action == "snooze":
        updates["snoozed_until"] = now + 4 * 3600
        updates["snooze_set_at"] = float(row.get("last_activity_at") or now)
    else:
        return {"ok": False, "error": f"unknown action: {action}"}

    if updates:
        DB.upsert_conversation(cid, updates)
    sync_res = apply_patch(DB, cid, patch, reason=action) if patch else {"ok": True, "synced": False, "queued": False}
    return {"ok": True, "syncResult": sync_res}


@mcp.tool(name="app_update_task", meta=APP_ONLY_META)
def app_update_task(
    conversation_id: str,
    action: str,
    core_title: str | None = None,
    bucket: str | None = None,
    note: str | None = None,
    locked: bool | None = None,
) -> dict[str, Any]:
    res = _apply_single_task_action(
        conversation_id, action, core_title=core_title, bucket=bucket, note=note, locked=locked
    )
    if not res.get("ok"):
        return res
    return {
        "ok": True,
        "syncResult": res["syncResult"],
        "inbox": _build_inbox_payload(include_archived=False, refresh=False),
    }


@mcp.tool(name="app_batch_tasks", meta=APP_ONLY_META)
def app_batch_tasks(conversation_ids: list[str], action: str) -> dict[str, Any]:
    done = 0
    synced = 0
    queued = 0
    for cid in conversation_ids[:100]:
        r = _apply_single_task_action(cid, action)
        if r.get("ok"):
            done += 1
            sr = r.get("syncResult") or {}
            if sr.get("synced"):
                synced += 1
            elif sr.get("queued"):
                queued += 1
    return {
        "ok": True,
        "count": done,
        "synced": synced,
        "queued": queued,
        "inbox": _build_inbox_payload(include_archived=False, refresh=False),
    }


@mcp.tool(name="app_flush_sync_outbox", meta=APP_ONLY_META)
def app_flush_sync_outbox() -> dict[str, Any]:
    res = flush_outbox(DB)
    return {"flush": res, "sync": get_sync_mode(DB), "inbox": _build_inbox_payload(include_archived=False, refresh=False)}


@mcp.tool(name="app_regen_title", meta=APP_ONLY_META)
def app_regen_title(conversation_id: str) -> dict[str, Any]:
    from workhub.worker import run_single_title_job

    res = run_single_title_job(DB, DATA_DIR, conversation_id, force=True)
    return {"result": res, "inbox": _build_inbox_payload(include_archived=False, refresh=False)}


@mcp.tool(name="app_batch_retitle", meta=APP_ONLY_META)
def app_batch_retitle(conversation_ids: list[str] | None = None, limit: int = 20) -> dict[str, Any]:
    from workhub.worker import run_single_title_job

    cap = max(1, min(int(limit or 20), 40))
    targets: list[str] = []
    if conversation_ids:
        targets = [c for c in conversation_ids[:cap]]
    else:
        for row in DB.list_conversations(include_archived=False):
            if not row.get("core_title_locked") and row.get("core_title_source") != "deepseek":
                targets.append(row["conversation_id"])
                if len(targets) >= cap:
                    break
    updated = 0
    errors = 0
    for cid in targets:
        r = run_single_title_job(DB, DATA_DIR, cid, force=False)
        if r.get("ok") or r.get("changed"):
            updated += 1
        elif r.get("error"):
            errors += 1
    return {
        "ok": True,
        "processed": len(targets),
        "updated": updated,
        "errors": errors,
        "inbox": _build_inbox_payload(include_archived=False, refresh=False),
    }


def main() -> None:
    global DATA_DIR, DB, DOCS
    parser = argparse.ArgumentParser(description="Work Hub MCP App server")
    parser.add_argument("--data-dir", dest="data_dir", default=None)
    args, _ = parser.parse_known_args()
    if args.data_dir:
        DATA_DIR = resolve_data_dir(args.data_dir)
        DB = WorkHubDB(DATA_DIR)
        DOCS = DocsService(DATA_DIR, DB)
    probe_env("mcp", DB, test_rpc=True)
    mcp.run()


if __name__ == "__main__":
    main()
