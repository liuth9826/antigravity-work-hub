"""SQLite WAL store (workhub.db) and flock-safe legacy state.json wrapper."""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterator

DEFAULT_PREFS: dict[str, Any] = {
    "default_view": "inbox",
    "default_layout": "board",
    "title_sync_enabled": True,
    "deepseek_base_url": "https://api.deepseek.com",
    "deepseek_model": "deepseek-chat",
    "deepseek_thinking_mode": "auto",
    "archivable_after_hours": 48,
    "qa_archivable_hours": 12,
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS conversations_state (
  conversation_id         TEXT PRIMARY KEY,
  project_id              TEXT NOT NULL DEFAULT 'outside-of-project',
  project_name            TEXT NOT NULL DEFAULT '独立对话',
  workspace_path          TEXT NOT NULL DEFAULT '',
  bucket                  TEXT NOT NULL DEFAULT 'review',
  substate                TEXT NOT NULL DEFAULT 'done',
  manual_bucket           TEXT DEFAULT NULL,
  reason_text             TEXT NOT NULL DEFAULT '',
  pending_tool            TEXT NOT NULL DEFAULT '',
  pending_tool_since      REAL NOT NULL DEFAULT 0,
  is_running              INTEGER NOT NULL DEFAULT 0,
  fully_idle              INTEGER NOT NULL DEFAULT 1,
  termination_reason      TEXT NOT NULL DEFAULT '',
  steps_done              INTEGER NOT NULL DEFAULT 0,
  steps_total             INTEGER NOT NULL DEFAULT 0,
  current_step_title      TEXT NOT NULL DEFAULT '',
  steps_json              TEXT NOT NULL DEFAULT '[]',
  prefix_text             TEXT NOT NULL DEFAULT '',
  core_title              TEXT NOT NULL DEFAULT '',
  core_title_source       TEXT NOT NULL DEFAULT 'none',
  core_title_locked       INTEGER NOT NULL DEFAULT 0,
  observed_initial_title  TEXT NOT NULL DEFAULT '',
  last_synced_full_title  TEXT NOT NULL DEFAULT '',
  native_title_observed   TEXT NOT NULL DEFAULT '',
  user_turn_count         INTEGER NOT NULL DEFAULT 0,
  last_titled_turn_count  INTEGER NOT NULL DEFAULT 0,
  last_titled_at          REAL NOT NULL DEFAULT 0,
  last_titled_tokens_json TEXT NOT NULL DEFAULT '[]',
  transcript_path         TEXT NOT NULL DEFAULT '',
  transcript_mtime_ns     INTEGER NOT NULL DEFAULT 0,
  transcript_size         INTEGER NOT NULL DEFAULT 0,
  transcript_offset       INTEGER NOT NULL DEFAULT 0,
  first_user_input        TEXT NOT NULL DEFAULT '',
  last_user_input         TEXT NOT NULL DEFAULT '',
  last_assistant_snippet  TEXT NOT NULL DEFAULT '',
  last_error_text         TEXT NOT NULL DEFAULT '',
  ai_summary              TEXT NOT NULL DEFAULT '',
  ai_next_action          TEXT NOT NULL DEFAULT '',
  files_edited_in_turn    INTEGER NOT NULL DEFAULT 0,
  linked_doc_keys_json    TEXT NOT NULL DEFAULT '[]',
  subagent_running_count  INTEGER NOT NULL DEFAULT 0,
  last_activity_at        REAL NOT NULL DEFAULT 0,
  last_user_view_at       REAL NOT NULL DEFAULT 0,
  marked_as_unread        INTEGER NOT NULL DEFAULT 0,
  user_acked_at           REAL NOT NULL DEFAULT 0,
  snoozed_until           REAL NOT NULL DEFAULT 0,
  snooze_set_at           REAL NOT NULL DEFAULT 0,
  local_note              TEXT NOT NULL DEFAULT '',
  local_archived          INTEGER NOT NULL DEFAULT 0,
  pinned                  INTEGER NOT NULL DEFAULT 0,
  starred                 INTEGER NOT NULL DEFAULT 0,
  archived                INTEGER NOT NULL DEFAULT 0,
  last_hook_event         TEXT NOT NULL DEFAULT '',
  last_hook_at            REAL NOT NULL DEFAULT 0,
  updated_at              REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_conv_bucket ON conversations_state(archived, local_archived, bucket, pinned DESC, last_activity_at DESC);
CREATE INDEX IF NOT EXISTS idx_conv_project ON conversations_state(project_id, bucket);

CREATE TABLE IF NOT EXISTS sync_outbox (
  conversation_id   TEXT PRIMARY KEY,
  patch_json        TEXT NOT NULL,
  expected_title    TEXT NOT NULL DEFAULT '',
  reason            TEXT NOT NULL DEFAULT '',
  not_before        REAL NOT NULL DEFAULT 0,
  queued_at         REAL NOT NULL,
  attempts          INTEGER NOT NULL DEFAULT 0,
  last_error        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS title_jobs (
  conversation_id   TEXT PRIMARY KEY,
  reason            TEXT NOT NULL,
  priority          INTEGER NOT NULL DEFAULT 10,
  status            TEXT NOT NULL DEFAULT 'pending',
  requested_at      REAL NOT NULL,
  cooldown_until    REAL NOT NULL DEFAULT 0,
  attempts          INTEGER NOT NULL DEFAULT 0,
  last_error        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS doc_cache (
  path              TEXT PRIMARY KEY,
  mtime_ns          INTEGER NOT NULL,
  size_bytes        INTEGER NOT NULL,
  sha256_short      TEXT NOT NULL,
  title             TEXT NOT NULL,
  summary           TEXT NOT NULL,
  category          TEXT NOT NULL,
  plain_text        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS meta (
  key               TEXT PRIMARY KEY,
  value_json        TEXT NOT NULL,
  updated_at        REAL NOT NULL
);
"""


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def default_state() -> dict[str, Any]:
    return {
        "storage": {},
        "pinned": [],
        "hidden": [],
        "extra_dirs": [],
        "last_sync": None,
        "work_hub_prefs": dict(DEFAULT_PREFS),
    }


def _state_path(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "state.json"


@contextlib.contextmanager
def file_lock(lock_path: Path, exclusive: bool = True) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _normalize_state(raw: Any) -> dict[str, Any]:
    state = default_state()
    if not isinstance(raw, dict):
        return state
    for k in ("storage", "pinned", "hidden", "extra_dirs", "last_sync", "work_hub_prefs"):
        if k in raw:
            state[k] = raw[k]
    if not isinstance(state["storage"], dict):
        state["storage"] = {}
    for k in ("pinned", "hidden", "extra_dirs"):
        if not isinstance(state[k], list):
            state[k] = []
    prefs = dict(DEFAULT_PREFS)
    if isinstance(state.get("work_hub_prefs"), dict):
        prefs.update(state["work_hub_prefs"])
    state["work_hub_prefs"] = prefs
    return state


def load_state_json(data_dir: Path) -> dict[str, Any]:
    path = _state_path(data_dir)
    if not path.exists():
        return default_state()
    try:
        return _normalize_state(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        return default_state()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_state_json(data_dir: Path, state: dict[str, Any]) -> None:
    path = _state_path(data_dir)
    with file_lock(data_dir / "state.json.lock", exclusive=True):
        _atomic_write_json(path, _normalize_state(state))


def update_state_json(data_dir: Path, mutator: Callable[[dict[str, Any]], Any]) -> tuple[dict[str, Any], Any]:
    path = _state_path(data_dir)
    with file_lock(data_dir / "state.json.lock", exclusive=True):
        current = default_state()
        if path.exists():
            try:
                current = _normalize_state(json.loads(path.read_text(encoding="utf-8")))
            except Exception:
                current = default_state()
        result = mutator(current)
        _atomic_write_json(path, _normalize_state(current))
        return current, result


class WorkHubDB:
    """Thread- and multi-process-safe SQLite WAL repository."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "workhub.db"
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=NORMAL;")
        con.execute("PRAGMA busy_timeout=5000;")
        con.execute("PRAGMA foreign_keys=ON;")
        return con

    def run_write(self, fn: Callable[[sqlite3.Connection], Any], retries: int = 4) -> Any:
        last_err: Exception | None = None
        for attempt in range(retries):
            con = self.connect()
            try:
                con.execute("BEGIN IMMEDIATE;")
                res = fn(con)
                con.execute("COMMIT;")
                return res
            except sqlite3.OperationalError as exc:
                try:
                    con.execute("ROLLBACK;")
                except Exception:
                    pass
                last_err = exc
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    time.sleep(0.03 * (attempt + 1))
                    continue
                raise
            except Exception:
                try:
                    con.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                con.close()
        if last_err:
            raise last_err

    def run_read(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        con = self.connect()
        try:
            return fn(con)
        finally:
            con.close()

    def init_schema(self) -> None:
        con = self.connect()
        try:
            con.executescript(SCHEMA_SQL)
            existing_cols = {
                str(r["name"])
                for r in con.execute("PRAGMA table_info(conversations_state)").fetchall()
            }
            for col_name, col_def in (
                ("ai_summary", "TEXT NOT NULL DEFAULT ''"),
                ("ai_next_action", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in existing_cols:
                    try:
                        con.execute(
                            f"ALTER TABLE conversations_state ADD COLUMN {col_name} {col_def}"
                        )
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
        finally:
            con.close()

    def get_meta(self, key: str, default: Any = None) -> Any:
        def _q(con: sqlite3.Connection) -> Any:
            row = con.execute("SELECT value_json FROM meta WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value_json"])
            except Exception:
                return default

        return self.run_read(_q)

    def set_meta(self, key: str, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False)
        ts = time.time()

        def _w(con: sqlite3.Connection) -> None:
            con.execute(
                "INSERT INTO meta (key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (key, payload, ts),
            )

        self.run_write(_w)

    def get_conversation(self, conv_id: str) -> dict[str, Any] | None:
        def _q(con: sqlite3.Connection) -> dict[str, Any] | None:
            row = con.execute(
                "SELECT * FROM conversations_state WHERE conversation_id = ?", (conv_id,)
            ).fetchone()
            return dict(row) if row else None

        return self.run_read(_q)

    def upsert_conversation(self, conv_id: str, fields: dict[str, Any]) -> None:
        if not fields:
            return
        data = dict(fields)
        data["conversation_id"] = conv_id
        data.setdefault("updated_at", time.time())
        cols = list(data.keys())
        placeholders = ", ".join("?" for _ in cols)
        updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "conversation_id")
        sql = (
            f"INSERT INTO conversations_state ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(conversation_id) DO UPDATE SET {updates}"
        )
        vals = [data[c] for c in cols]

        def _w(con: sqlite3.Connection) -> None:
            con.execute(sql, vals)

        self.run_write(_w)

    def list_conversations(self, include_archived: bool = False) -> list[dict[str, Any]]:
        def _q(con: sqlite3.Connection) -> list[dict[str, Any]]:
            if include_archived:
                rows = con.execute(
                    "SELECT * FROM conversations_state ORDER BY pinned DESC, last_activity_at DESC"
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT * FROM conversations_state "
                    "WHERE archived = 0 AND local_archived = 0 "
                    "ORDER BY pinned DESC, last_activity_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

        return self.run_read(_q)

    def enqueue_outbox(
        self,
        conv_id: str,
        patch: dict[str, Any],
        *,
        expected_title: str = "",
        reason: str = "",
        not_before: float = 0.0,
    ) -> None:
        if not patch:
            return
        ts = time.time()

        def _w(con: sqlite3.Connection) -> None:
            row = con.execute(
                "SELECT patch_json, expected_title, not_before FROM sync_outbox WHERE conversation_id = ?",
                (conv_id,),
            ).fetchone()
            merged: dict[str, Any] = {}
            old_expected = ""
            if row:
                try:
                    merged = json.loads(row["patch_json"])
                except Exception:
                    merged = {}
                old_expected = row["expected_title"] or ""
            merged.update(patch)
            exp = expected_title or old_expected
            nb = max(float(not_before or 0.0), float(row["not_before"] or 0.0)) if (row and not_before > 0) else float(not_before or 0.0)
            con.execute(
                "INSERT INTO sync_outbox (conversation_id, patch_json, expected_title, reason, not_before, queued_at, attempts, last_error) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, '') "
                "ON CONFLICT(conversation_id) DO UPDATE SET "
                "patch_json=excluded.patch_json, expected_title=excluded.expected_title, "
                "reason=excluded.reason, not_before=excluded.not_before, queued_at=excluded.queued_at, "
                "last_error=''",
                (conv_id, json.dumps(merged, ensure_ascii=False), exp, reason, nb, ts),
            )

        self.run_write(_w)

    def get_outbox_items(self, ready_only: bool = False) -> list[dict[str, Any]]:
        now = time.time()

        def _q(con: sqlite3.Connection) -> list[dict[str, Any]]:
            if ready_only:
                rows = con.execute(
                    "SELECT * FROM sync_outbox WHERE not_before <= ? ORDER BY queued_at ASC", (now,)
                ).fetchall()
            else:
                rows = con.execute("SELECT * FROM sync_outbox ORDER BY queued_at ASC").fetchall()
            return [dict(r) for r in rows]

        return self.run_read(_q)

    def count_outbox(self) -> int:
        return int(self.run_read(lambda con: con.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()[0]))

    def enqueue_title_job(self, conv_id: str, reason: str, priority: int = 10) -> None:
        ts = time.time()

        def _w(con: sqlite3.Connection) -> None:
            row = con.execute(
                "SELECT priority, status, cooldown_until FROM title_jobs WHERE conversation_id = ?",
                (conv_id,),
            ).fetchone()
            if row and row["status"] == "running" and reason != "manual_regen":
                return
            if row and row["cooldown_until"] > ts and reason not in ("manual_regen", "initial"):
                return
            new_prio = min(priority, int(row["priority"])) if row else priority
            con.execute(
                "INSERT INTO title_jobs (conversation_id, reason, priority, status, requested_at, cooldown_until, attempts, last_error) "
                "VALUES (?, ?, ?, 'pending', ?, 0, 0, '') "
                "ON CONFLICT(conversation_id) DO UPDATE SET "
                "reason=CASE WHEN excluded.priority <= title_jobs.priority THEN excluded.reason ELSE title_jobs.reason END, "
                "priority=excluded.priority, "
                "status='pending', "
                "requested_at=excluded.requested_at, "
                "last_error=''",
                (conv_id, reason, new_prio, ts),
            )

        self.run_write(_w)

    def claim_title_job(self) -> dict[str, Any] | None:
        ts = time.time()

        def _w(con: sqlite3.Connection) -> dict[str, Any] | None:
            row = con.execute(
                "SELECT * FROM title_jobs WHERE status = 'pending' AND cooldown_until <= ? "
                "ORDER BY priority ASC, requested_at ASC LIMIT 1",
                (ts,),
            ).fetchone()
            if not row:
                return None
            con.execute(
                "UPDATE title_jobs SET status = 'running', attempts = attempts + 1 WHERE conversation_id = ?",
                (row["conversation_id"],),
            )
            return dict(row)

        return self.run_write(_w)

    def finish_title_job(
        self, conv_id: str, *, ok: bool, error: str = "", cooldown_sec: float = 0.0
    ) -> None:
        ts = time.time()

        def _w(con: sqlite3.Connection) -> None:
            if ok:
                con.execute("DELETE FROM title_jobs WHERE conversation_id = ?", (conv_id,))
            else:
                con.execute(
                    "UPDATE title_jobs SET status = 'failed', cooldown_until = ?, last_error = ? WHERE conversation_id = ?",
                    (ts + cooldown_sec, error[:240], conv_id),
                )

        self.run_write(_w)

    def get_doc_cache_map(self) -> dict[str, dict[str, Any]]:
        def _q(con: sqlite3.Connection) -> dict[str, dict[str, Any]]:
            rows = con.execute("SELECT * FROM doc_cache").fetchall()
            return {r["path"]: dict(r) for r in rows}

        return self.run_read(_q)

    def upsert_doc_cache_batch(self, items: list[dict[str, Any]]) -> None:
        if not items:
            return

        def _w(con: sqlite3.Connection) -> None:
            con.executemany(
                "INSERT INTO doc_cache (path, mtime_ns, size_bytes, sha256_short, title, summary, category, plain_text) "
                "VALUES (:path, :mtime_ns, :size_bytes, :sha256_short, :title, :summary, :category, :plain_text) "
                "ON CONFLICT(path) DO UPDATE SET "
                "mtime_ns=excluded.mtime_ns, size_bytes=excluded.size_bytes, sha256_short=excluded.sha256_short, "
                "title=excluded.title, summary=excluded.summary, category=excluded.category, plain_text=excluded.plain_text",
                items,
            )

        self.run_write(_w)
