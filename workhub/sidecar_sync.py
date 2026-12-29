#!/usr/bin/env python3
"""Zero-quota Antigravity Plugin Sidecar for instant Work Hub native sidebar title sync.

- Strictly local Python process (NEVER calls LLMs or agentapi new-conversation).
- Probes boolean-only LS RPC availability into meta.env_probe_sidecar (NEVER logs/persists secrets).
- When ANTIGRAVITY_LS_ADDRESS + ANTIGRAVITY_CSRF_TOKEN are provided by Antigravity, watches
  workhub.db sync_outbox every 0.25s and flushes updates immediately after Stop/PreToolUse hooks.
"""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from workhub.conversation_sync import flush_outbox, has_ls_env, probe_env
from workhub.db import WorkHubDB
from workhub.paths import resolve_data_dir

_STOP = False


def _on_signal(_signum: int, _frame: object) -> None:
    global _STOP
    _STOP = True


def main() -> int:
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    data_dir = resolve_data_dir(os.environ.get("PLUGIN_DATA") or None)
    db = WorkHubDB(data_dir)

    ag_keys = sorted(
        k for k in os.environ.keys()
        if k.startswith(("ANTIGRAVITY_", "PLUGIN_", "ROADMAP_HUB_", "WORKHUB_"))
    )
    probe = probe_env("sidecar", db, test_rpc=True)
    db.set_meta("env_probe_sidecar_keys", ag_keys)
    print(
        f"[workhub-sync] started has_ls={probe['has_ls_addr']} has_csrf={probe['has_csrf']} "
        f"rpc_ok={probe['rpc_ok']} keys={ag_keys}",
        flush=True,
    )

    if not has_ls_env():
        # Exit cleanly (0) so restart_policy=on-failure does not spin.
        print("[workhub-sync] LS env unavailable in sidecar context; exiting cleanly.", flush=True)
        return 0

    last_probe_at = time.time()
    while not _STOP:
        try:
            ready = db.get_outbox_items(ready_only=True)
            if ready:
                res = flush_outbox(db, include_delayed=False)
                if res.get("flushed") or res.get("dropped") or res.get("failed"):
                    print(
                        f"[workhub-sync] flushed={res.get('flushed', 0)} dropped={res.get('dropped', 0)} "
                        f"failed={res.get('failed', 0)} pending={res.get('pending', 0)}",
                        flush=True,
                    )
            now = time.time()
            if now - last_probe_at >= 1800:
                probe_env("sidecar", db, test_rpc=True)
                last_probe_at = now
        except Exception as exc:
            print(f"[workhub-sync] loop error: {type(exc).__name__}", flush=True)
        time.sleep(0.25)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
