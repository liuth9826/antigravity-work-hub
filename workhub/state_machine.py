"""Deterministic 4-bucket state machine, full-width prefixes, manual lock detection, and drift scoring."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

# Full-width PingFangSC glyphs (adv=14.00) avoid mixed fallback sizing on macOS.
PREFIX_ERROR = "● 出错"
PREFIX_DECISION = "◆ 待拍板"
PREFIX_CONFIRM = "◆ 待确认"
PREFIX_RUNNING = ""
PREFIX_REVIEW = ""
STALE_RUNNING_SEC = 900.0
EXIT_PLAN_DEBOUNCE_SEC = 2.0

WORKHUB_PREFIX_RE = re.compile(
    r"^[◉◔◎○●◆◇■□]\s*(?:待拍板|待确认|出错|运行中|待验收|可归档|\d+/\d+)\s*·\s*"
)
ANY_EMOJI_PREFIX_RE = re.compile(r"^[◉◔◎○●◆◇■□🔴🔵🟡⚪▸⚡⏳👀📌]\s*")

DECISION_PHRASE_RE = re.compile(
    r"(?:选哪个|哪一个|哪一块|哪个方案|方案\s*[A-D1-4].{0,40}方案\s*[B-D2-4]|请拍板|请决定|你倾向哪|怎么选|①.{1,60}②|A\).{1,60}B\)|which option|which approach)",
    re.IGNORECASE | re.DOTALL,
)
CONFIRM_PHRASE_RE = re.compile(
    r"(?:请确认|是否需要|要不要|是否继续|确认后我|回复.{0,12}(?:即可|我就|开工)|可以吗|方便吗|需要我.{0,20}吗|同意吗|满意吗|should I|would you like|shall I|let me know)",
    re.IGNORECASE,
)
CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
URL_RE = re.compile(r"https?://\S+")

ASCII_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]{2,}")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

STOP_TOKENS = {
    "的", "了", "吗", "呢", "啊", "吧", "我", "你", "他", "它", "这", "那", "是", "在", "有", "和", "就", "都",
    "一个", "这个", "那个", "什么", "怎么", "可以", "帮我", "一下", "现在", "看看", "继续", "好的", "可以",
    "the", "and", "for", "with", "that", "this", "from", "you", "your", "are", "was", "have", "can", "will",
}


@dataclass(frozen=True)
class StateDecision:
    bucket: Literal["needs_you", "in_progress", "review", "archivable"]
    substate: str
    prefix: str
    reason_text: str


def strip_workhub_prefix(title: str) -> str:
    t = (title or "").strip()
    while True:
        nt = WORKHUB_PREFIX_RE.sub("", t).strip()
        if nt == t:
            break
        t = nt
    return t


def clean_core_title(title: str, *, project_name: str = "", max_width: int = 24) -> str:
    t = strip_workhub_prefix(title or "")
    t = ANY_EMOJI_PREFIX_RE.sub("", t).strip()
    t = re.sub(r"[\r\n\t]+", " ", t)
    t = re.sub(r"[`\"“”‘’#*_]+", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    # Deduplicate leading project prefix when conversation already lives inside that project folder.
    if project_name and project_name not in ("独立对话", "outside-of-project", "CLI Project"):
        proj_esc = re.escape(project_name)
        stripped = re.sub(rf"^{proj_esc}\s*[-_:：/·|]\s*", "", t, flags=re.IGNORECASE).strip()
        if len(stripped) >= 4:
            t = stripped
    # Truncate cleanly by display width (CJK = 1.0, ASCII = 0.55).
    out: list[str] = []
    width = 0.0
    for ch in t:
        w = 1.0 if ord(ch) > 127 else 0.55
        if width + w > max_width:
            break
        out.append(ch)
        width += w
    res = "".join(out).rstrip(" -_:：/·,，.。")
    return res or "未命名任务"


def format_native_title(prefix: str, core_title: str) -> str:
    core = strip_workhub_prefix(core_title)
    if not core:
        core = "未命名任务"
    p = (prefix or "").strip()
    return f"{p} · {core}" if p else core


def prefix_for_bucket(bucket: str) -> str:
    return PREFIX_CONFIRM if bucket == "needs_you" else ""


def build_signals(
    *,
    archived: Any = 0,
    local_archived: Any = 0,
    manual_bucket: Any = None,
    pending_tool: Any = "",
    pending_tool_since: Any = 0.0,
    termination_reason: Any = "",
    last_step_status: Any = "",
    last_error_text: Any = "",
    is_running: Any = 0,
    fully_idle: Any = True,
    steps_done: Any = 0,
    steps_total: Any = 0,
    last_activity_at: Any = 0.0,
    last_hook_at: Any = 0.0,
    last_user_view_at: Any = 0.0,
    user_acked_at: Any = 0.0,
    files_edited_in_turn: Any = 0,
    linked_docs_count: Any = 0,
    user_turn_count: Any = 0,
    last_assistant_snippet: Any = "",
    marked_as_unread: Any = 0,
    subagent_running_count: Any = 0,
) -> dict[str, Any]:
    return {
        "archived": bool(archived),
        "local_archived": bool(local_archived),
        "manual_bucket": manual_bucket,
        "pending_tool": str(pending_tool or ""),
        "pending_tool_since": float(pending_tool_since or 0.0),
        "termination_reason": str(termination_reason or ""),
        "last_step_status": str(last_step_status or ""),
        "last_error_text": str(last_error_text or ""),
        "is_running": bool(is_running),
        "fully_idle": bool(fully_idle),
        "steps_done": int(steps_done or 0),
        "steps_total": int(steps_total or 0),
        "last_activity_at": float(last_activity_at or 0.0),
        "last_hook_at": float(last_hook_at or 0.0),
        "last_user_view_at": float(last_user_view_at or 0.0),
        "user_acked_at": float(user_acked_at or 0.0),
        "files_edited_in_turn": int(files_edited_in_turn or 0),
        "linked_docs_count": int(linked_docs_count or 0),
        "user_turn_count": int(user_turn_count or 0),
        "last_assistant_snippet": str(last_assistant_snippet or ""),
        "marked_as_unread": bool(marked_as_unread),
        "subagent_running_count": int(subagent_running_count or 0),
    }


def detect_manual_native_edit(
    *,
    live_title: str,
    observed_initial_title: str,
    last_synced_full_title: str,
    current_core_title: str,
) -> tuple[bool, str]:
    """Distinguish real user manual edits from existing Antigravity auto-titles.

    - Before Work Hub ever writes back (`last_synced_full_title == ""`), only lock if
      `live_title` changed away from `observed_initial_title`.
    - After Work Hub writes back, only lock if `live_title` diverges from `last_synced_full_title`
      AND its stripped core differs from `current_core_title`.
    """
    live = (live_title or "").strip()
    if not live:
        return False, ""
    stripped = strip_workhub_prefix(live)
    if not stripped:
        return False, ""
    if last_synced_full_title:
        if live != last_synced_full_title.strip() and stripped != (current_core_title or "").strip():
            return True, stripped
        return False, ""
    if observed_initial_title and live != observed_initial_title.strip():
        return True, stripped
    return False, ""


def _strip_code_and_urls(text: str) -> str:
    t = CODE_FENCE_RE.sub(" ", text or "")
    t = URL_RE.sub(" ", t)
    return t.strip()


def _detect_tail_question(assistant_text: str) -> str | None:
    """Return 'decision', 'confirm', or None from the final non-code assistant paragraph."""
    cleaned = _strip_code_and_urls(assistant_text)
    if not cleaned:
        return None
    tail = cleaned[-400:].strip()
    # Ignore pure URLs / code or tiny acks
    if len(tail) < 8:
        return None
    if DECISION_PHRASE_RE.search(tail):
        return "decision"
    last_lines = [ln.strip() for ln in tail.splitlines() if ln.strip()][-3:]
    last_chunk = "\n".join(last_lines)
    if CONFIRM_PHRASE_RE.search(last_chunk):
        return "confirm"
    # Trailing question mark with an explicit interrogative lead
    if last_lines and re.search(r"[？?]\s*$", last_lines[-1]):
        if re.search(r"(?:你|是否|要不要|先|还是|怎么|哪个|需要|可以|确认|觉得|倾向)", last_lines[-1]):
            return "confirm"
    return None


def classify_conversation(signals: dict[str, Any], *, now_ts: float | None = None) -> StateDecision:
    """Pure deterministic 4-bucket classifier (P0..P8), 0 LLM, 0 Antigravity quota."""
    import time as _time

    now = now_ts if now_ts is not None else _time.time()

    archived = bool(signals.get("archived") or signals.get("local_archived"))
    if archived:
        return StateDecision("archivable", "archived", "", "已归档")

    manual_bucket = signals.get("manual_bucket")
    steps_done = int(signals.get("steps_done") or 0)
    steps_total = int(signals.get("steps_total") or 0)
    if manual_bucket in ("needs_you", "in_progress", "review", "archivable"):
        if manual_bucket == "needs_you":
            return StateDecision("needs_you", "confirm", PREFIX_CONFIRM, "手动标记待处理")
        if manual_bucket == "in_progress":
            return StateDecision("in_progress", "steps" if steps_total > 0 else "running", PREFIX_RUNNING, "手动标记进行中")
        if manual_bucket == "review":
            return StateDecision("review", "done", PREFIX_REVIEW, "手动标记待验收")
        return StateDecision("archivable", "stale", "", "手动标记可归档")

    pending_tool = str(signals.get("pending_tool") or "").strip()
    pending_since = float(signals.get("pending_tool_since") or 0.0)
    if pending_tool == "ask_question":
        return StateDecision("needs_you", "decision", PREFIX_DECISION, "等待回答 ask_question")
    if pending_tool in ("exit_plan_mode", "request_feedback", "RequestFeedback"):
        if pending_tool != "exit_plan_mode" or pending_since <= 0 or (now - pending_since >= EXIT_PLAN_DEBOUNCE_SEC):
            return StateDecision("needs_you", "confirm", PREFIX_CONFIRM, f"等待确认 {pending_tool}")

    term_reason = str(signals.get("termination_reason") or "").upper()
    last_step_status = str(signals.get("last_step_status") or "").upper()
    last_error = str(signals.get("last_error_text") or "").strip()
    is_running = bool(signals.get("is_running"))
    fully_idle = bool(signals.get("fully_idle", True))
    last_activity_at = float(signals.get("last_activity_at") or 0.0)
    last_hook_at = float(signals.get("last_hook_at") or 0.0)
    last_user_view_at = float(signals.get("last_user_view_at") or 0.0)
    user_acked_at = float(signals.get("user_acked_at") or 0.0)
    files_edited = int(signals.get("files_edited_in_turn") or 0)
    linked_docs_count = int(signals.get("linked_docs_count") or 0)
    user_turn_count = int(signals.get("user_turn_count") or 0)
    assistant_snippet = str(signals.get("last_assistant_snippet") or "")
    marked_unread = bool(signals.get("marked_as_unread"))
    subagent_running = int(signals.get("subagent_running_count") or 0)

    if is_running and last_hook_at > 0 and (now - last_hook_at > STALE_RUNNING_SEC):
        is_running = False

    # P3: Errors / budget limits (unless already running again or acked).
    is_acked = user_acked_at > 0 and user_acked_at >= last_activity_at
    if not is_running and not is_acked:
        if term_reason in ("ERROR", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED"):
            return StateDecision("needs_you", "error", PREFIX_ERROR, f"执行异常中止（{term_reason}）")
        if last_step_status == "ERROR" and last_error:
            return StateDecision("needs_you", "error", PREFIX_ERROR, f"末步出错：{last_error[:60]}")

    # P4: Active execution, background tasks, or open update_steps.
    if is_running or not fully_idle or subagent_running > 0:
        if steps_total > 0 and steps_done < steps_total:
            return StateDecision("in_progress", "steps", PREFIX_RUNNING, f"进行中 · 步骤 {steps_done}/{steps_total}")
        reason = f"子任务运行中 ({subagent_running})" if subagent_running > 0 and not is_running else "正在执行"
        if not fully_idle and not is_running:
            reason = "后台任务未完全结束"
        return StateDecision("in_progress", "running", PREFIX_RUNNING, reason)

    if steps_total > 0 and steps_done < steps_total:
        return StateDecision("in_progress", "steps", PREFIX_RUNNING, f"步骤未完成 {steps_done}/{steps_total}")

    age_hours = (now - last_activity_at) / 3600.0 if last_activity_at > 0 else 9999.0
    is_unread = marked_unread or (last_activity_at > 0 and last_user_view_at < last_activity_at - 1.0)

    # P5: Idle assistant waiting for decision / confirmation (within 7 days, not acked).
    if not is_acked and age_hours <= 168:
        q_kind = _detect_tail_question(assistant_snippet)
        if q_kind == "decision":
            return StateDecision("needs_you", "decision", PREFIX_DECISION, "AI 提出选项待拍板")
        if q_kind == "confirm":
            return StateDecision("needs_you", "confirm", PREFIX_CONFIRM, "AI 结尾待确认")

    # P6: User canceled.
    if term_reason == "USER_CANCELED" or last_step_status == "CANCELED":
        if age_hours <= 24:
            return StateDecision("review", "canceled", PREFIX_REVIEW, "已中断（24h 内）")
        return StateDecision("archivable", "canceled", "", "已中断超过 24h")

    # P8 (early check for acked / stale / pure Q&A).
    is_pure_qa = (files_edited == 0 and linked_docs_count == 0 and steps_total == 0 and user_turn_count <= 2)
    if is_acked and age_hours >= 48:
        return StateDecision("archivable", "completed", "", "已验收且超过 48h")
    if is_acked:
        return StateDecision("archivable", "completed", "", "已标记验收")
    if not is_unread and age_hours > 48 and (steps_total == 0 or steps_done >= steps_total):
        return StateDecision("archivable", "stale", "", "已读且静默超过 48h")
    if is_pure_qa and age_hours > 12:
        return StateDecision("archivable", "stale", "", "纯问答静默超过 12h")
    if age_hours > 168:
        return StateDecision("archivable", "stale", "", "静默超过 7 天")

    # P7: Review / deliverable / recent completion.
    if steps_total > 0 and steps_done >= steps_total:
        return StateDecision("review", "done", PREFIX_REVIEW, f"全部步骤完成 ({steps_done}/{steps_total})")
    if linked_docs_count > 0 or files_edited > 0:
        detail = f"已产出 {linked_docs_count} 份文档" if linked_docs_count > 0 else f"已编辑 {files_edited} 处文件"
        return StateDecision("review", "done", PREFIX_REVIEW, f"{detail}待验收")
    return StateDecision("review", "done", PREFIX_REVIEW, "未读回复待查看" if is_unread else "已完成待确认")


def extract_lexical_tokens(text: str) -> list[str]:
    """Extract ASCII words and CJK 2-grams for 0-LLM Jaccard topic drift checks."""
    low = _strip_code_and_urls(text).lower()
    tokens: set[str] = set()
    for m in ASCII_TOKEN_RE.findall(low):
        if m not in STOP_TOKENS:
            tokens.add(m)
    for run in CJK_RUN_RE.findall(low):
        if len(run) == 1:
            if run not in STOP_TOKENS:
                tokens.add(run)
        else:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg not in STOP_TOKENS:
                    tokens.add(bg)
    return sorted(tokens)[:120]


def compute_drift_score(baseline_tokens: list[str] | set[str], recent_text: str) -> float:
    """Weighted Jaccard distance in [0, 1].

    ASCII identifiers (len >= 4) carry weight 5.0 so follow-up turns referencing
    the same symbol do not trigger spurious retitling.
    """
    base = set(baseline_tokens or ())
    recent = set(extract_lexical_tokens(recent_text))
    if not base or not recent:
        return 0.0

    def _weight(tok: str) -> float:
        return 5.0 if (tok.isascii() and len(tok) >= 4) else 1.0

    inter = sum(_weight(t) for t in (base & recent))
    union = sum(_weight(t) for t in (base | recent))
    if union == 0:
        return 0.0
    return 1.0 - (inter / union)


def is_greeting_only(text: str) -> bool:
    t = re.sub(r"[\s!！。.,，?？~～]+", "", (text or "").lower())
    if len(t) < 6:
        return True
    if t in {"你好", "您好", "在吗", "继续", "好的", "开始吧", "开工", "可以", "收到", "谢谢", "hello", "hi", "ok", "okay", "continue", "go", "yes"}:
        return True
    return False
