"""ConversationService HTTP client, boolean-only env probe, and SyncTransport."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

from .db import WorkHubDB, now_iso
from .state_machine import detect_manual_native_edit, format_native_title

SERVICE_PREFIX = "/product.v1.ConversationService/"


def get_ls_creds_in_memory() -> tuple[str, str]:
    """Read LS address & CSRF token strictly from process env (never persisted or logged)."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    return addr, token


def has_ls_env() -> bool:
    addr, token = get_ls_creds_in_memory()
    return bool(addr and token)


def call_conversation_service(method: str, body: dict[str, Any], timeout: float = 4.0) -> tuple[bool, int | None, dict[str, Any] | str]:
    addr, token = get_ls_creds_in_memory()
    if not addr or not token:
        return False, None, "ls_env_unavailable"
    url = f"http://{addr}{SERVICE_PREFIX}{method}"
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    # Bypass system HTTP proxies for localhost LS calls.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(resp.getcode())
            text = resp.read().decode("utf-8", errors="replace")
            try:
                return True, status, json.loads(text) if text else {}
            except json.JSONDecodeError:
                return True, status, {}
    except urllib.error.HTTPError as exc:
        return False, int(exc.code), f"http_{exc.code}"
    except Exception as exc:
        return False, None, type(exc).__name__


def probe_env(context_name: str, db: WorkHubDB | None = None, *, test_rpc: bool = True) -> dict[str, Any]:
    """Record strictly boolean/status probe info. NEVER writes CSRF token or address."""
    addr, token = get_ls_creds_in_memory()
    result: dict[str, Any] = {
        "context": context_name,
        "has_ls_addr": bool(addr),
        "has_csrf": bool(token),
        "rpc_ok": False,
        "http_status": None,
        "error": "",
        "probed_at": now_iso(),
    }
    if test_rpc and addr and token:
        ok, status, data = call_conversation_service("ListConversations", {"pageSize": 1}, timeout=2.5)
        result["rpc_ok"] = bool(ok)
        result["http_status"] = status
        if not ok:
            result["error"] = str(data)[:80]
    if db is not None:
        try:
            db.set_meta(f"env_probe_{context_name}", result)
        except Exception:
            pass
    return result


def get_sync_mode(db: WorkHubDB) -> dict[str, Any]:
    mcp_probe = db.get_meta("env_probe_mcp") or {}
    hook_probe = db.get_meta("env_probe_hook") or {}
    sidecar_probe = db.get_meta("env_probe_sidecar") or {}
    mcp_ok = bool(mcp_probe.get("rpc_ok"))
    hook_ok = bool(hook_probe.get("rpc_ok"))
    sidecar_ok = bool(sidecar_probe.get("rpc_ok"))
    if sidecar_ok:
        mode = "direct_sidecar"
        label = "Sidecar 实时同步"
    elif mcp_ok and hook_ok:
        mode = "direct_all"
        label = "原生侧栏直连同步"
    elif hook_ok and not mcp_ok:
        mode = "direct_hook_worker"
        label = "Hook 自动同步"
    elif mcp_ok and not hook_ok:
        mode = "direct_mcp"
        label = "MCP 直连同步"
    else:
        mode = "outbox_cli_batch"
        label = "本地队列模式"
    return {
        "mode": mode,
        "label": label,
        "mcp_probe": mcp_probe,
        "hook_probe": hook_probe,
        "sidecar_probe": sidecar_probe,
        "pending_outbox": db.count_outbox(),
    }


def list_all_conversations_rpc(include_archived: bool = False, max_pages: int = 10) -> tuple[bool, list[dict[str, Any]]]:
    """Paginated ListConversations via nextPageToken."""
    if not has_ls_env():
        return False, []
    collected: list[dict[str, Any]] = []
    page_token = ""
    for _ in range(max_pages):
        body: dict[str, Any] = {"pageSize": 100, "includeArchived": include_archived}
        if page_token:
            body["pageToken"] = page_token
        ok, _status, data = call_conversation_service("ListConversations", body, timeout=5.0)
        if not ok or not isinstance(data, dict):
            return (len(collected) > 0), collected
        batch = data.get("conversations") or []
        if isinstance(batch, list):
            collected.extend(batch)
        page_token = str(data.get("nextPageToken") or "").strip()
        if not page_token:
            break
    return True, collected


def _check_and_respect_native_edit(db: WorkHubDB, conv_id: str, patch: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """If patching title, verify user hasn't manually edited native title first."""
    if "title" not in patch:
        return patch, ""
    row = db.get_conversation(conv_id)
    if not row:
        return patch, str(patch.get("title") or "")
    ok, _status, data = call_conversation_service("GetConversation", {"conversationId": conv_id}, timeout=3.0)
    if not ok or not isinstance(data, dict):
        return patch, str(patch.get("title") or "")
    conv = data.get("conversation") if "conversation" in data else data
    ann = (conv or {}).get("annotations") or {}
    live_title = str(ann.get("title") or "").strip()
    if not live_title:
        return patch, str(patch.get("title") or "")
    edited, new_core = detect_manual_native_edit(
        live_title=live_title,
        observed_initial_title=row.get("observed_initial_title") or "",
        last_synced_full_title=row.get("last_synced_full_title") or "",
        current_core_title=row.get("core_title") or "",
    )
    if edited and new_core:
        prefix = row.get("prefix_text") or ""
        new_full = format_native_title(prefix, new_core)
        db.upsert_conversation(
            conv_id,
            {
                "core_title": new_core,
                "core_title_source": "user_native",
                "core_title_locked": 1,
                "native_title_observed": live_title,
            },
        )
        updated = dict(patch)
        updated["title"] = new_full
        return updated, new_full
    return patch, str(patch.get("title") or "")


def _commit_patch_rpc(
    db: WorkHubDB,
    conv_id: str,
    patch: dict[str, Any],
) -> tuple[bool, int | None, str, dict[str, Any], str]:
    final_patch, final_title = _check_and_respect_native_edit(db, conv_id, patch)
    ok, status, err = call_conversation_service(
        "UpdateConversation",
        {"conversationId": conv_id, "annotations": final_patch},
        timeout=4.0,
    )
    if ok:
        updates: dict[str, Any] = {}
        if "title" in final_patch:
            updates["last_synced_full_title"] = final_title or final_patch["title"]
            updates["native_title_observed"] = final_title or final_patch["title"]
        if "pinned" in final_patch:
            updates["pinned"] = 1 if final_patch["pinned"] else 0
        if "starred" in final_patch:
            updates["starred"] = 1 if final_patch["starred"] else 0
        if "archived" in final_patch:
            updates["archived"] = 1 if final_patch["archived"] else 0
            updates["local_archived"] = 1 if final_patch["archived"] else 0
        if updates:
            db.upsert_conversation(conv_id, updates)
        db.run_write(lambda con, c=conv_id: con.execute("DELETE FROM sync_outbox WHERE conversation_id = ?", (c,)))
    return ok, status, str(err or ""), final_patch, final_title


def apply_patch(
    db: WorkHubDB,
    conv_id: str,
    patch: dict[str, Any],
    *,
    expected_title: str = "",
    reason: str = "",
    not_before: float = 0.0,
    allow_direct: bool = True,
) -> dict[str, Any]:
    """Send annotation patch directly when LS env is available, else coalesce into sync_outbox."""
    if not patch:
        return {"ok": True, "synced": False, "queued": False}
    if allow_direct and not_before <= time.time() and has_ls_env():
        ok, status, err, final_patch, final_title = _commit_patch_rpc(db, conv_id, patch)
        if ok:
            return {"ok": True, "synced": True, "queued": False, "title": final_title}
        db.enqueue_outbox(conv_id, final_patch, expected_title=final_title or expected_title, reason=reason, not_before=not_before)
        return {"ok": False, "synced": False, "queued": True, "error": f"status={status}:{err}"}

    db.enqueue_outbox(conv_id, patch, expected_title=expected_title, reason=reason, not_before=not_before)
    return {"ok": True, "synced": False, "queued": True}


def flush_outbox(db: WorkHubDB, *, include_delayed: bool = False) -> dict[str, Any]:
    """Flush coalesced sync_outbox items to ConversationService when LS env is available."""
    if not has_ls_env():
        return {"ok": False, "error": "当前进程未继承 ANTIGRAVITY_LS_ADDRESS / CSRF，请在 Antigravity 终端或 Agent Shell 执行 flush。", "pending": db.count_outbox(), "flushed": 0}
    items = db.get_outbox_items(ready_only=not include_delayed)
    flushed = 0
    dropped = 0
    failed = 0
    errors: list[str] = []
    for item in items:
        cid = item["conversation_id"]
        try:
            patch = json.loads(item["patch_json"])
        except Exception:
            db.run_write(lambda con, c=cid: con.execute("DELETE FROM sync_outbox WHERE conversation_id = ?", (c,)))
            dropped += 1
            continue
        ok, status, err, _final_patch, _final_title = _commit_patch_rpc(db, cid, patch)
        if ok:
            flushed += 1
        elif status in (400, 404):
            db.run_write(lambda con, c=cid: con.execute("DELETE FROM sync_outbox WHERE conversation_id = ?", (c,)))
            dropped += 1
            errors.append(f"{cid[:8]}:dropped_status={status}")
        else:
            failed += 1
            next_attempts = int(item.get("attempts") or 0) + 1
            backoff_sec = min(300.0, float(2 ** min(next_attempts, 8)))
            retry_at = time.time() + backoff_sec
            msg = f"status={status}:{err}"
            errors.append(f"{cid[:8]}:{msg}")
            db.run_write(
                lambda con, c=cid, m=msg, nb=retry_at: con.execute(
                    "UPDATE sync_outbox SET attempts = attempts + 1, not_before = ?, last_error = ? WHERE conversation_id = ?",
                    (nb, m[:200], c),
                )
            )
    return {
        "ok": failed == 0,
        "flushed": flushed,
        "dropped": dropped,
        "failed": failed,
        "pending": db.count_outbox(),
        "errors": errors[:5],
    }
