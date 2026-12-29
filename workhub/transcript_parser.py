"""Incremental transcript.jsonl parser (handles double-JSON args & truncated_fields fallback)."""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
EDIT_TOOL_NAMES = {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
INTERACTIVE_TOOLS = {"ask_question", "request_feedback", "RequestFeedback", "exit_plan_mode"}
TAIL_READ_BYTES = 48 * 1024


def _maybe_json(val: Any) -> Any:
    if isinstance(val, str):
        s = val.strip()
        if (s.startswith("[") and s.endswith("]")) or (s.startswith("{") and s.endswith("}")) or (s.startswith('"') and s.endswith('"')):
            try:
                return json.loads(s)
            except Exception:
                return val
    return val


def parse_user_text(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    m = USER_REQUEST_RE.search(raw)
    text = m.group(1) if m else raw
    text = re.sub(r"\s+", " ", text).strip()
    return text[:400]


def clean_assistant_snippet(raw: Any, max_len: int = 320) -> str:
    if not isinstance(raw, str):
        return ""
    t = re.sub(r"```.*?```", " [代码块] ", raw, flags=re.DOTALL)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > max_len:
        t = t[-max_len:].lstrip()
    return t


def parse_steps_arg(args: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int, str]:
    raw_steps = _maybe_json(args.get("steps"))
    if not isinstance(raw_steps, list):
        return [], 0, 0, ""
    steps: list[dict[str, Any]] = []
    done = 0
    current = ""
    for item in raw_steps:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("text") or "").strip()
        status = str(item.get("status") or "pending").lower()
        is_done = status == "done"
        if is_done:
            done += 1
        elif status == "in_progress" and not current:
            current = title
        steps.append({"text": title, "status": status, "done": is_done})
    if not current:
        for s in steps:
            if not s["done"] and s["status"] not in ("skipped",):
                current = s["text"]
                break
    return steps, done, len(steps), current


def extract_question_preview(tool_name: str, args: dict[str, Any]) -> str:
    if tool_name == "ask_question":
        qs = _maybe_json(args.get("questions"))
        if isinstance(qs, list) and qs and isinstance(qs[0], dict):
            q = str(qs[0].get("question") or "").strip()
            opts = qs[0].get("options") or []
            if opts and isinstance(opts, list):
                opt_str = " / ".join(str(o)[:24] for o in opts[:3])
                return f"{q[:180]}（选项：{opt_str}）"
            return q[:240]
    if tool_name == "exit_plan_mode":
        plan = _maybe_json(args.get("plan"))
        if isinstance(plan, str) and plan.strip():
            first_line = plan.strip().splitlines()[0][:180]
            return f"计划待确认：{first_line}"
    if tool_name in ("request_feedback", "RequestFeedback"):
        return "等待确认反馈"
    return ""


def _parse_iso_ts(raw: Any) -> float:
    if not isinstance(raw, str) or not raw:
        return 0.0
    try:
        s = raw.replace("Z", "+00:00")
        return dt.datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def _lookup_full_step(full_path: Path, step_index: int) -> dict[str, Any] | None:
    """Recover a single truncated step from sibling transcript_full.jsonl."""
    if not full_path.is_file():
        return None
    try:
        size = full_path.stat().st_size
        with full_path.open("rb") as fh:
            if size > 512 * 1024:
                fh.seek(size - 512 * 1024)
                fh.readline()
            data = fh.read().decode("utf-8", errors="replace")
        for line in reversed(data.splitlines()):
            if f'"step_index":{step_index}' not in line and f'"step_index": {step_index}' not in line:
                continue
            try:
                obj = json.loads(line)
                if obj.get("step_index") == step_index:
                    return obj
            except Exception:
                continue
    except Exception:
        return None
    return None


def _empty_acc(prev: dict[str, Any] | None = None) -> dict[str, Any]:
    if prev:
        try:
            steps = json.loads(prev.get("steps_json") or "[]")
            if not isinstance(steps, list):
                steps = []
        except Exception:
            steps = []
        return {
            "first_user_input": str(prev.get("first_user_input") or ""),
            "last_user_input": str(prev.get("last_user_input") or ""),
            "last_assistant_snippet": str(prev.get("last_assistant_snippet") or ""),
            "last_error_text": str(prev.get("last_error_text") or ""),
            "last_step_status": "",
            "pending_tool": str(prev.get("pending_tool") or ""),
            "pending_tool_since": float(prev.get("pending_tool_since") or 0.0),
            "steps": steps,
            "steps_done": int(prev.get("steps_done") or 0),
            "steps_total": int(prev.get("steps_total") or 0),
            "current_step_title": str(prev.get("current_step_title") or ""),
            "files_edited_in_turn": int(prev.get("files_edited_in_turn") or 0),
            "user_turn_count": int(prev.get("user_turn_count") or 0),
            "last_ts": float(prev.get("last_activity_at") or 0.0),
        }
    return {
        "first_user_input": "",
        "last_user_input": "",
        "last_assistant_snippet": "",
        "last_error_text": "",
        "last_step_status": "",
        "pending_tool": "",
        "pending_tool_since": 0.0,
        "steps": [],
        "steps_done": 0,
        "steps_total": 0,
        "current_step_title": "",
        "files_edited_in_turn": 0,
        "user_turn_count": 0,
        "last_ts": 0.0,
    }


def _apply_record(acc: dict[str, Any], obj: dict[str, Any], full_path: Path, is_tail_candidate: bool) -> None:
    trunc = obj.get("truncated_fields") or []
    if is_tail_candidate and trunc and isinstance(trunc, list) and any(k in ("tool_calls", "content") for k in trunc):
        step_idx = obj.get("step_index")
        if isinstance(step_idx, int):
            recovered = _lookup_full_step(full_path, step_idx)
            if recovered:
                obj = recovered

    src = str(obj.get("source") or "")
    typ = str(obj.get("type") or "")
    status = str(obj.get("status") or "").upper()
    ts = _parse_iso_ts(obj.get("created_at"))
    if ts > acc["last_ts"]:
        acc["last_ts"] = ts

    if src == "USER_EXPLICIT" or typ == "USER_INPUT":
        utext = parse_user_text(obj.get("content"))
        if utext:
            if not acc["first_user_input"]:
                acc["first_user_input"] = utext
            acc["last_user_input"] = utext
        acc["user_turn_count"] += 1
        acc["files_edited_in_turn"] = 0
        acc["pending_tool"] = ""
        acc["pending_tool_since"] = 0.0
        acc["last_error_text"] = ""
        acc["last_step_status"] = status or "DONE"
        return

    if typ == "ERROR_MESSAGE" or status == "ERROR":
        err = str(obj.get("error") or obj.get("content") or "ERROR").strip()
        acc["last_error_text"] = err[:240]
        acc["last_step_status"] = "ERROR"
        return

    if typ == "PLANNER_RESPONSE":
        acc["last_step_status"] = status or "DONE"
        if status == "DONE":
            # A subsequent successful planner turn clears an older step error.
            acc["last_error_text"] = ""
        content = obj.get("content")
        if isinstance(content, str) and content.strip():
            acc["last_assistant_snippet"] = clean_assistant_snippet(content)
        tool_calls = obj.get("tool_calls") or []
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                if name == "update_steps":
                    steps, done, total, current = parse_steps_arg(args)
                    if total > 0:
                        acc["steps"] = steps
                        acc["steps_done"] = done
                        acc["steps_total"] = total
                        acc["current_step_title"] = current
                elif name in EDIT_TOOL_NAMES:
                    acc["files_edited_in_turn"] += 1
                elif name in INTERACTIVE_TOOLS and is_tail_candidate:
                    acc["pending_tool"] = name
                    acc["pending_tool_since"] = ts or acc["last_ts"]
                    qprev = extract_question_preview(name, args)
                    if qprev:
                        acc["last_assistant_snippet"] = qprev
        return

    if typ == "GENERIC":
        if status:
            acc["last_step_status"] = status
        content = obj.get("content")
        if isinstance(content, str) and "Created the following subagent" not in content:
            if acc["pending_tool"] == "ask_question" and "Selected" in content:
                acc["pending_tool"] = ""
                acc["pending_tool_since"] = 0.0
            elif acc["pending_tool"] == "exit_plan_mode" and "Plan mode is off" in content:
                acc["pending_tool"] = ""
                acc["pending_tool_since"] = 0.0
        if status == "ERROR":
            acc["last_error_text"] = str(content or "tool_error").strip()[:240]
        elif status == "CANCELED":
            acc["last_step_status"] = "CANCELED"


def parse_transcript_incremental(
    transcript_path: Path,
    prev_row: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Incrementally parse transcript.jsonl using (mtime_ns, size, offset) cursor."""
    if not transcript_path.is_file():
        return {
            "changed": False,
            "transcript_mtime_ns": 0,
            "transcript_size": 0,
            "transcript_offset": 0,
            "signals": _empty_acc(prev_row),
        }
    try:
        st = transcript_path.stat()
    except OSError:
        return {
            "changed": False,
            "transcript_mtime_ns": 0,
            "transcript_size": 0,
            "transcript_offset": 0,
            "signals": _empty_acc(prev_row),
        }
    mtime_ns = int(st.st_mtime_ns)
    size = int(st.st_size)
    prev_mtime = int((prev_row or {}).get("transcript_mtime_ns") or 0)
    prev_size = int((prev_row or {}).get("transcript_size") or 0)
    prev_offset = int((prev_row or {}).get("transcript_offset") or 0)

    if prev_row and mtime_ns == prev_mtime and size == prev_size and prev_offset == size:
        return {
            "changed": False,
            "transcript_mtime_ns": mtime_ns,
            "transcript_size": size,
            "transcript_offset": prev_offset,
            "signals": _empty_acc(prev_row),
        }

    # Incremental read if file only grew; otherwise full/tail reset.
    incremental = bool(prev_row and 0 < prev_offset <= size and size >= prev_size)
    acc = _empty_acc(prev_row if incremental else None)
    full_path = transcript_path.with_name("transcript_full.jsonl")
    read_offset = prev_offset if incremental else 0

    try:
        with transcript_path.open("rb") as fh:
            if not incremental and size > 256 * 1024:
                # Read head for first_user_input, then tail for recent state/steps.
                head_chunk = fh.read(16 * 1024).decode("utf-8", errors="replace")
                for line in head_chunk.splitlines()[:5]:
                    try:
                        obj = json.loads(line)
                        if obj.get("source") == "USER_EXPLICIT" or obj.get("type") == "USER_INPUT":
                            ut = parse_user_text(obj.get("content"))
                            if ut:
                                acc["first_user_input"] = ut
                                break
                    except Exception:
                        continue
                tail_start = max(0, size - TAIL_READ_BYTES)
                fh.seek(tail_start)
                if tail_start > 0:
                    fh.readline()
                raw = fh.read()
                new_offset = size
            else:
                fh.seek(read_offset)
                raw = fh.read()
                new_offset = read_offset + len(raw)
    except OSError:
        return {
            "changed": False,
            "transcript_mtime_ns": mtime_ns,
            "transcript_size": size,
            "transcript_offset": prev_offset,
            "signals": acc,
        }

    lines = raw.decode("utf-8", errors="replace").splitlines()
    # Ignore trailing partial line if file write is still in progress.
    if lines and raw and not raw.endswith(b"\n"):
        new_offset -= len(lines[-1].encode("utf-8", errors="replace"))
        lines = lines[:-1]

    total_lines = len(lines)
    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        is_tail = idx >= max(0, total_lines - 8)
        _apply_record(acc, obj, full_path, is_tail)

    return {
        "changed": True,
        "transcript_mtime_ns": mtime_ns,
        "transcript_size": size,
        "transcript_offset": min(max(0, new_offset), size),
        "signals": acc,
    }
