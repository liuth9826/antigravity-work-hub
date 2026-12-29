"""Unified CLI (`bin/workhub-ctl`): probe, config-llm, set-deepseek-key, flush, backfill, status."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .conv_source import sync_conversations_snapshot
from .conversation_sync import flush_outbox, get_sync_mode, probe_env
from .db import WorkHubDB, load_state_json, update_state_json
from .deepseek_client import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    DEFAULT_THINKING_MODE,
    KEYCHAIN_SERVICE,
    THINKING_MODES,
    get_llm_status,
    test_llm_connection,
)
from .docs_service import DocsService
from .paths import resolve_data_dir
from .worker import run_single_title_job


def cmd_probe(args: argparse.Namespace, db: WorkHubDB) -> int:
    term_probe = probe_env("terminal", None, test_rpc=True)
    sync_mode = get_sync_mode(db)
    print(
        json.dumps(
            {
                "terminal_probe": term_probe,
                "mcp_probe": sync_mode["mcp_probe"],
                "hook_probe": sync_mode["hook_probe"],
                "sidecar_probe": sync_mode["sidecar_probe"],
                "effective_mode": sync_mode["mode"],
                "label": sync_mode["label"],
                "pending_outbox": sync_mode["pending_outbox"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _store_keychain_key(key: str) -> tuple[bool, str]:
    if sys.platform != "darwin":
        return False, "macOS Keychain is only available on macOS; set WORK_HUB_LLM_API_KEY or DEEPSEEK_API_KEY in your environment instead."
    user = os.environ.get("USER", "").strip()
    if not user:
        return False, "无法确定当前 macOS 用户名 ($USER)"
    # Use `security -i` via stdin so secret NEVER appears in argv or shell history.
    escaped_key = key.replace("\\", "\\\\").replace('"', '\\"')
    stdin_cmd = f'add-generic-password -U -a "{user}" -s "{KEYCHAIN_SERVICE}" -w "{escaped_key}"\n'
    proc = subprocess.run(
        ["security", "-i"],
        input=stdin_cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return False, f"写入 Keychain 失败（exit={proc.returncode}）：{proc.stderr.strip()}"
    return True, f"已安全写入 macOS Keychain（service={KEYCHAIN_SERVICE}, account={user}）。"


def cmd_set_deepseek_key(_args: argparse.Namespace, _db: WorkHubDB) -> int:
    key = getpass.getpass("请输入 API Key（输入隐藏，直接写入 macOS Keychain，不落盘）: ").strip()
    if not key:
        print("未输入任何内容，已取消。", file=sys.stderr)
        return 1
    ok, msg = _store_keychain_key(key)
    print(msg, file=(sys.stdout if ok else sys.stderr))
    return 0 if ok else 1


def cmd_config_llm(args: argparse.Namespace, _db: WorkHubDB, data_dir: Path) -> int:
    cur_prefs = load_state_json(data_dir).get("work_hub_prefs", {})
    cur_url = str(cur_prefs.get("deepseek_base_url") or DEFAULT_BASE_URL)
    cur_model = str(cur_prefs.get("deepseek_model") or DEFAULT_MODEL)
    cur_thinking = str(cur_prefs.get("deepseek_thinking_mode") or DEFAULT_THINKING_MODE)
    interactive = (
        args.base_url is None
        and args.model is None
        and args.thinking is None
        and not args.set_key
        and not args.test
    )

    new_url = cur_url
    new_model = cur_model
    new_thinking = cur_thinking
    want_set_key = args.set_key
    want_test = args.test

    if interactive:
        entered_url = input(f"API Base URL [{cur_url}]: ").strip()
        if entered_url:
            new_url = entered_url
        entered_model = input(f"Model ID [{cur_model}]: ").strip()
        if entered_model:
            new_model = entered_model
        entered_thinking = input(f"Thinking Mode (max/high/auto/disabled) [{cur_thinking}]: ").strip().lower()
        if entered_thinking:
            new_thinking = entered_thinking
        key = getpass.getpass("API Key（留空保留现有 Keychain 凭据，输入隐藏不落盘）: ").strip()
        if key:
            ok, msg = _store_keychain_key(key)
            if not ok:
                print(msg, file=sys.stderr)
                return 1
            print(msg)
        want_test = True
    else:
        if args.base_url is not None:
            new_url = args.base_url.strip()
        if args.model is not None:
            new_model = args.model.strip()
        if args.thinking is not None:
            new_thinking = args.thinking.strip().lower()

    if not new_url.startswith(("http://", "https://")):
        print("API Base URL 必须以 http:// 或 https:// 开头", file=sys.stderr)
        return 1
    if not new_model:
        print("Model ID 不能为空", file=sys.stderr)
        return 1
    if new_thinking not in THINKING_MODES:
        print("Thinking Mode 仅支持 max / high / auto / disabled", file=sys.stderr)
        return 1

    if interactive or args.base_url is not None or args.model is not None or args.thinking is not None:
        def _save_llm_prefs(state: dict) -> dict:
            p = state.setdefault("work_hub_prefs", {})
            p["deepseek_base_url"] = new_url
            p["deepseek_model"] = new_model
            p["deepseek_thinking_mode"] = new_thinking
            return {"ok": True}

        update_state_json(data_dir, _save_llm_prefs)

    if want_set_key:
        key = getpass.getpass("请输入 API Key（输入隐藏，直接写入 macOS Keychain，不落盘）: ").strip()
        if not key:
            print("未输入任何内容，已取消。", file=sys.stderr)
            return 1
        ok, msg = _store_keychain_key(key)
        print(msg, file=(sys.stdout if ok else sys.stderr))
        if not ok:
            return 1

    status = get_llm_status(base_url=new_url, model=new_model, thinking_mode=new_thinking)
    if want_test:
        res = test_llm_connection(base_url=new_url, model=new_model, thinking_mode=new_thinking)
        print(json.dumps({"llm": status, "test": res}, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    print(json.dumps({"saved": True, "llm": status}, ensure_ascii=False, indent=2))
    return 0


def cmd_flush(args: argparse.Namespace, db: WorkHubDB) -> int:
    res = flush_outbox(db, include_delayed=args.include_delayed)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_backfill(args: argparse.Namespace, db: WorkHubDB, data_dir: Path) -> int:
    docs = DocsService(data_dir, db).discover_docs(include_hidden=True)
    rows = sync_conversations_snapshot(db, docs["items"], include_archived=False, allow_rpc=True)
    targets = []
    for r in rows:
        if r.get("core_title_locked"):
            continue
        if r.get("core_title_source") == "deepseek" and not args.force:
            continue
        if args.project and str(r.get("project_name") or "").lower() != args.project.lower():
            continue
        targets.append(r)
        if len(targets) >= args.limit:
            break

    if args.dry_run:
        preview = [
            {
                "id": r["conversation_id"][:8],
                "project": r["project_name"],
                "bucket": r["bucket"],
                "current_title": r["core_title"],
                "raw_title": r["observed_initial_title"],
            }
            for r in targets
        ]
        print(json.dumps({"dry_run": True, "count": len(preview), "targets": preview}, ensure_ascii=False, indent=2))
        return 0

    results = []
    for r in targets:
        res = run_single_title_job(db, data_dir, r["conversation_id"], force=args.force, reason="backfill")
        results.append({
            "id": r["conversation_id"][:8],
            "ok": res.get("ok"),
            "core_title": res.get("core_title"),
            "ai_summary": res.get("ai_summary", ""),
            "source": res.get("source"),
            "error": res.get("error", ""),
        })
        time.sleep(0.5)
    print(json.dumps({"processed": len(results), "results": results}, ensure_ascii=False, indent=2))
    return 0


def cmd_status(_args: argparse.Namespace, db: WorkHubDB, data_dir: Path) -> int:
    docs = DocsService(data_dir, db).discover_docs(include_hidden=True)
    rows = sync_conversations_snapshot(db, docs["items"], include_archived=False, allow_rpc=False)
    buckets: dict[str, int] = {}
    for r in rows:
        b = str(r.get("bucket") or "review")
        buckets[b] = buckets.get(b, 0) + 1
    sync_mode = get_sync_mode(db)
    prefs = load_state_json(data_dir).get("work_hub_prefs", {})
    llm = get_llm_status(
        base_url=str(prefs.get("deepseek_base_url") or DEFAULT_BASE_URL),
        model=str(prefs.get("deepseek_model") or DEFAULT_MODEL),
        thinking_mode=str(prefs.get("deepseek_thinking_mode") or DEFAULT_THINKING_MODE),
    )
    print(
        json.dumps(
            {
                "data_dir": str(data_dir),
                "active_conversations": len(rows),
                "buckets": buckets,
                "docs_visible": docs["stats"]["visibleCount"],
                "docs_total_files": docs["stats"]["totalFiles"],
                "sync": sync_mode,
                "deepseek": llm,
                "llm": llm,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="workhub-ctl", description="Work Hub operations CLI")
    parser.add_argument("--data-dir", dest="data_dir", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe", help="Show boolean-only LS env probe status")
    p_llm = sub.add_parser("config-llm", help="Configure custom OpenAI-compatible API Base URL, model, and Keychain key")
    p_llm.add_argument("--base-url", dest="base_url", default=None)
    p_llm.add_argument("--model", dest="model", default=None)
    p_llm.add_argument("--thinking", dest="thinking", choices=list(THINKING_MODES), default=None)
    p_llm.add_argument("--set-key", dest="set_key", action="store_true")
    p_llm.add_argument("--test", dest="test", action="store_true")
    sub.add_parser("set-deepseek-key", help="Store API key in macOS Keychain via stdin")
    p_flush = sub.add_parser("flush", help="Flush sync_outbox to native ConversationService")
    p_flush.add_argument("--include-delayed", action="store_true")

    p_bf = sub.add_parser("backfill", help="Rate-limited DeepSeek retitling for existing conversations")
    p_bf.add_argument("--limit", type=int, default=20)
    p_bf.add_argument("--project", default=None)
    p_bf.add_argument("--dry-run", action="store_true")
    p_bf.add_argument("--force", action="store_true")

    sub.add_parser("status", help="Show compact Work Hub health summary")
    args = parser.parse_args()
    data_dir = resolve_data_dir(args.data_dir)
    db = WorkHubDB(data_dir)

    if args.cmd == "probe":
        return cmd_probe(args, db)
    if args.cmd == "config-llm":
        return cmd_config_llm(args, db, data_dir)
    if args.cmd == "set-deepseek-key":
        return cmd_set_deepseek_key(args, db)
    if args.cmd == "flush":
        return cmd_flush(args, db)
    if args.cmd == "backfill":
        return cmd_backfill(args, db, data_dir)
    if args.cmd == "status":
        return cmd_status(args, db, data_dir)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
