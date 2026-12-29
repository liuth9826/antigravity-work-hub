"""DeepSeek API client (OpenAI-compatible) with Keychain lookup, redaction, and heuristic fallback."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from .state_machine import clean_core_title, is_greeting_only

KEYCHAIN_SERVICE = "work-hub-deepseek"
KEYCHAIN_SERVICES = ("work-hub-deepseek", "work-hub-llm", "deepseek")
ENV_KEY_NAMES = ("WORK_HUB_LLM_API_KEY", "WORK_HUB_DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY")
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"
DEFAULT_THINKING_MODE = "auto"
THINKING_MODES = ("max", "high", "auto", "disabled")
_VERSION_SUFFIX_RE = re.compile(r"/v\d+$")
_FENCE_RE = re.compile(r"^```(?:json)?\s*([\s\S]*?)\s*```$", re.IGNORECASE)


def normalize_thinking_mode(mode: str | None) -> str:
    m = str(mode or "").strip().lower()
    return m if m in THINKING_MODES else DEFAULT_THINKING_MODE


def _thinking_payload_params(thinking_mode: str, *, for_test: bool = False) -> dict[str, Any]:
    mode = normalize_thinking_mode(thinking_mode)
    if mode == "max":
        return {
            "thinking": {"type": "enabled"},
            "reasoning_effort": "max",
            "max_tokens": 1024 if for_test else 4096,
        }
    if mode == "high":
        return {
            "thinking": {"type": "enabled"},
            "reasoning_effort": "high",
            "max_tokens": 1024 if for_test else 2048,
        }
    if mode == "auto":
        return {"max_tokens": 512 if for_test else 2048}
    return {
        "thinking": {"type": "disabled"},
        "max_tokens": 128 if for_test else 512,
    }


def _extract_reasoning_tokens(body: dict[str, Any]) -> int | None:
    try:
        details = (body.get("usage") or {}).get("completion_tokens_details") or {}
        val = details.get("reasoning_tokens")
        return int(val) if val is not None else None
    except Exception:
        return None

REDACT_PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{12,}", re.IGNORECASE), "Bearer [REDACTED]"),
    (
        re.compile(
            r"(?i)\b(password|passwd|api[_-]?key|access[_-]?token|csrf[_-]?token|secret|cookie)\s*([:=])\s*['\"]?[^\s'\",;&]{6,}"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"https?://[^/\s:@]+:[^/\s@]+@"), "https://[REDACTED]@"),
    (re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z ]+ PRIVATE KEY-----"), "[REDACTED_PEM]"),
]


def redact_secrets(text: str) -> str:
    out = text or ""
    for pat, repl in REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def build_chat_completions_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible base URL to its /chat/completions endpoint."""
    endpoint = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    if not endpoint:
        endpoint = DEFAULT_BASE_URL
    if endpoint.endswith("/chat/completions"):
        return endpoint
    if _VERSION_SUFFIX_RE.search(endpoint):
        return f"{endpoint}/chat/completions"
    return f"{endpoint}/v1/chat/completions"


def resolve_api_key() -> tuple[str, str]:
    """Return (api_key, source_name). Key stays strictly in process memory."""
    for env_name in ENV_KEY_NAMES:
        val = os.environ.get(env_name, "").strip()
        if val:
            return val, f"env:{env_name}"
    user = os.environ.get("USER", "").strip()
    if sys.platform == "darwin" and user:
        for svc in KEYCHAIN_SERVICES:
            try:
                proc = subprocess.run(
                    ["security", "find-generic-password", "-s", svc, "-a", user, "-w"],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                    check=False,
                )
                if proc.returncode == 0:
                    val = proc.stdout.strip()
                    if val:
                        return val, f"keychain:{svc}"
            except Exception:
                continue
    return "", "none"


def is_deepseek_configured() -> dict[str, Any]:
    key, source = resolve_api_key()
    return {"configured": bool(key), "source": source}


def get_llm_status(
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    thinking_mode: str = DEFAULT_THINKING_MODE,
) -> dict[str, Any]:
    clean_url = (base_url or DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
    clean_model = (model or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    key, source = resolve_api_key()
    return {
        "base_url": clean_url,
        "model": clean_model,
        "thinking_mode": normalize_thinking_mode(thinking_mode),
        "endpoint": build_chat_completions_url(clean_url),
        "configured": bool(key),
        "source": source,
    }


def _parse_model_json(content: str, *, is_drift_check: bool) -> dict[str, Any]:
    text = (content or "").strip()
    if not text:
        return {}
    fence = _FENCE_RE.match(text)
    if fence:
        text = fence.group(1).strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    if not is_drift_check:
        first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        if first_line and "{" not in first_line and "}" not in first_line:
            return {"changed": True, "core_title": first_line}
    return {}


def heuristic_title(
    *,
    raw_title: str = "",
    first_user_input: str = "",
    last_user_input: str = "",
    project_name: str = "",
) -> str:
    """Zero-API fallback title extractor."""
    candidate = (raw_title or "").strip()
    if not candidate or is_greeting_only(candidate):
        for text in (first_user_input, last_user_input):
            cleaned = re.sub(r"@\[[^\]]+\]", "", text or "").strip()
            cleaned = re.sub(r"^(?:请帮我|帮我|我想|我需要|你看我|请问|麻烦|能不能|可不可以|先帮我)\s*", "", cleaned)
            cleaned = re.split(r"[。\n；;，,？?]", cleaned, maxsplit=1)[0].strip()
            if cleaned and not is_greeting_only(cleaned):
                candidate = cleaned
                break
    return clean_core_title(candidate or "新任务", project_name=project_name, max_width=16)


def _post_chat_completions(
    endpoint: str,
    api_key: str,
    payload: dict[str, Any],
    timeout: float,
    *,
    retry_transient: bool = True,
) -> tuple[bool, int | None, dict[str, Any] | None, str]:
    body_payload = dict(payload)
    stripped_rf = False
    stripped_effort = False
    stripped_thinking = False
    transient_retried = False
    last_err = ""
    for _ in range(5):
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(body_payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
            return True, status, body, ""
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 422):
                if "response_format" in body_payload and not stripped_rf:
                    body_payload.pop("response_format", None)
                    stripped_rf = True
                    continue
                if "reasoning_effort" in body_payload and not stripped_effort:
                    body_payload.pop("reasoning_effort", None)
                    stripped_effort = True
                    continue
                if "thinking" in body_payload and not stripped_thinking:
                    body_payload.pop("thinking", None)
                    stripped_thinking = True
                    continue
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:240]
            except Exception:
                err_body = ""
            err_msg = redact_secrets(err_body).strip()
            last_err = f"HTTP {exc.code}: {err_msg}" if err_msg else f"http_{exc.code}"
            if retry_transient and exc.code in (429, 500, 502, 503, 504) and not transient_retried:
                transient_retried = True
                continue
            return False, exc.code, None, f"http_{exc.code}" if not err_msg else last_err
        except Exception as exc:
            last_err = redact_secrets(f"{type(exc).__name__}: {exc}")[:240]
            if retry_transient and not transient_retried:
                transient_retried = True
                continue
            return False, None, None, last_err
    return False, None, None, last_err or "request_failed"


def generate_core_title(
    *,
    project_name: str,
    current_core_title: str,
    raw_title: str,
    first_user_input: str,
    last_user_input: str,
    last_assistant_snippet: str,
    current_step_title: str = "",
    steps_summary: str = "",
    is_drift_check: bool = False,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    thinking_mode: str = DEFAULT_THINKING_MODE,
    timeout: float = 45.0,
) -> dict[str, Any]:
    """Call an OpenAI-compatible model to produce a core task name, summary, and next action."""
    mode = normalize_thinking_mode(thinking_mode)
    api_key, key_source = resolve_api_key()
    if not api_key:
        return {
            "ok": False,
            "fallback": True,
            "source": "heuristic",
            "changed": True,
            "core_title": heuristic_title(
                raw_title=raw_title,
                first_user_input=first_user_input,
                last_user_input=last_user_input,
                project_name=project_name,
            ),
            "ai_summary": "",
            "ai_next_action": "",
            "thinking_mode": mode,
            "reasoning_tokens": None,
            "error": "no_api_key",
        }

    in_project = bool(project_name and project_name not in ("独立对话", "outside-of-project", "CLI Project"))
    proj_rule = (
        f"- 该对话已在项目 `{project_name}` 下，**禁止**在标题中重复项目名 `{project_name}`，把字数留给具体任务。"
        if in_project
        else "- 这是独立对话，如能识别模块/产品名可简短带上。"
    )
    drift_rule = (
        f"- 这是**主题漂移复核**，当前核心标题为「{current_core_title}」。如果最近内容仍围绕同一主任务，必须返回 `\"changed\": false` 并保留原标题；只有明确转到全新任务时才返回 `\"changed\": true` 与新标题。无论是否变更，都要尽量给出最新 `ai_summary` 与 `ai_next_action`。"
        if is_drift_check and current_core_title
        else "- 请根据对话内容提炼一个简洁、具体的中文核心任务名，返回 `\"changed\": true`。"
    )

    context_blob = redact_secrets(
        "\n".join(
            [
                f"项目: {project_name or '独立对话'}",
                f"原标题: {raw_title[:120]}",
                f"首条需求: {first_user_input[:600]}",
                f"最新需求: {last_user_input[:600]}",
                f"当前步骤: {current_step_title[:120]}" if current_step_title else "",
                f"步骤列表:\n{steps_summary[:300]}" if steps_summary else "",
                f"最新回复摘要: {last_assistant_snippet[:600]}" if last_assistant_snippet else "",
            ]
        ).strip()
    )[:2400]

    system_prompt = (
        '你是侧栏对话标题与 Work Hub 任务摘要助手。只返回合法 JSON 对象：'
        '{"changed": boolean, "core_title": string, "ai_summary": string, "ai_next_action": string}。\n'
        "规范：\n"
        "- core_title：简洁简体中文（技术词保留英文如 SQL/API/Roadmap），长度 6–14 个汉字（不超过 22 显示宽度）。"
        "**禁止**包含任何状态词、进度数字（如 3/5、待确认）、Emoji、几何符号（◉◔◎○●◆◇）、引号或句号。\n"
        "- ai_summary：用 1–2 句简洁简体中文（不超过 80 字）概括任务目标与当前进展，供 Work Hub 卡片和详情抽屉展示；禁止 Markdown 语法或大段代码。\n"
        "- ai_next_action：用 1 句简洁简体中文（不超过 60 字）说明下一步需要用户拍板/确认/验收的动作；如已完结或无需操作则返回空字符串 \"\"。\n"
        f"{proj_rule}\n"
        f"{drift_rule}"
    )

    endpoint = build_chat_completions_url(base_url)
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.1,
        **_thinking_payload_params(mode, for_test=False),
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": context_blob},
        ],
    }

    ok, _status, body, err = _post_chat_completions(endpoint, api_key, payload, timeout=timeout, retry_transient=True)
    if ok and isinstance(body, dict):
        choice = body["choices"][0]
        finish_reason = str(choice.get("finish_reason") or "")
        content = choice["message"].get("content")
        reasoning_tokens = _extract_reasoning_tokens(body)
        if (not isinstance(content, str) or not content.strip()) and finish_reason == "length":
            return {
                "ok": False,
                "fallback": True,
                "source": "heuristic",
                "changed": False,
                "core_title": current_core_title,
                "ai_summary": "",
                "ai_next_action": "",
                "thinking_mode": mode,
                "reasoning_tokens": reasoning_tokens,
                "error": "truncated_empty_content",
            }
        parsed = _parse_model_json(content, is_drift_check=is_drift_check) if isinstance(content, str) else {}
        changed = bool(parsed.get("changed", not is_drift_check))
        raw_new = str(parsed.get("core_title") or "").strip()
        ai_summary = redact_secrets(str(parsed.get("ai_summary") or "").strip())[:120]
        ai_next_action = redact_secrets(str(parsed.get("ai_next_action") or "").strip())[:90]
        if is_drift_check and not changed:
            return {
                "ok": True,
                "fallback": False,
                "source": "deepseek",
                "key_source": key_source,
                "changed": False,
                "core_title": current_core_title,
                "ai_summary": ai_summary,
                "ai_next_action": ai_next_action,
                "thinking_mode": mode,
                "reasoning_tokens": reasoning_tokens,
            }
        cleaned = clean_core_title(raw_new, project_name=project_name, max_width=22)
        if not cleaned or cleaned == "未命名任务":
            return {
                "ok": False,
                "fallback": True,
                "source": "heuristic",
                "changed": False,
                "core_title": current_core_title,
                "ai_summary": ai_summary,
                "ai_next_action": ai_next_action,
                "thinking_mode": mode,
                "reasoning_tokens": reasoning_tokens,
                "error": "empty_model_title",
            }
        return {
            "ok": True,
            "fallback": False,
            "source": "deepseek",
            "key_source": key_source,
            "changed": True,
            "core_title": cleaned,
            "ai_summary": ai_summary,
            "ai_next_action": ai_next_action,
            "thinking_mode": mode,
            "reasoning_tokens": reasoning_tokens,
        }

    return {
        "ok": False,
        "fallback": True,
        "source": "heuristic",
        "changed": False,
        "core_title": current_core_title or heuristic_title(
            raw_title=raw_title,
            first_user_input=first_user_input,
            last_user_input=last_user_input,
            project_name=project_name,
        ),
        "ai_summary": "",
        "ai_next_action": "",
        "thinking_mode": mode,
        "reasoning_tokens": None,
        "error": err or "request_failed",
    }


def test_llm_connection(
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    thinking_mode: str = DEFAULT_THINKING_MODE,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Probe an OpenAI-compatible chat/completions endpoint without returning or logging secrets."""
    mode = normalize_thinking_mode(thinking_mode)
    clean_url = (base_url or "").strip()
    clean_model = (model or "").strip()
    if not clean_url.startswith(("http://", "https://")):
        return {
            "ok": False,
            "endpoint": "",
            "model": clean_model,
            "thinking_mode": mode,
            "reasoning_tokens": None,
            "key_source": "none",
            "latency_ms": 0,
            "status": None,
            "error": "Base URL 必须以 http:// 或 https:// 开头",
            "sample": "",
        }
    if not clean_model:
        return {
            "ok": False,
            "endpoint": build_chat_completions_url(clean_url),
            "model": "",
            "thinking_mode": mode,
            "reasoning_tokens": None,
            "key_source": "none",
            "latency_ms": 0,
            "status": None,
            "error": "模型 ID 不能为空",
            "sample": "",
        }

    endpoint = build_chat_completions_url(clean_url)
    api_key, key_source = resolve_api_key()
    if not api_key:
        return {
            "ok": False,
            "endpoint": endpoint,
            "model": clean_model,
            "thinking_mode": mode,
            "reasoning_tokens": None,
            "key_source": key_source,
            "latency_ms": 0,
            "status": None,
            "error": "未配置 API Key（macOS 可运行 workhub-ctl config-llm --set-key，其他平台请设置 WORK_HUB_LLM_API_KEY 环境变量）",
            "sample": "",
        }

    payload: dict[str, Any] = {
        "model": clean_model,
        "temperature": 0,
        **_thinking_payload_params(mode, for_test=True),
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": '只返回 JSON 对象：{"ok": true}'},
            {"role": "user", "content": "ping"},
        ],
    }

    t0 = time.monotonic()
    ok, status, body, err = _post_chat_completions(endpoint, api_key, payload, timeout=timeout, retry_transient=False)
    latency_ms = int((time.monotonic() - t0) * 1000)
    if ok and isinstance(body, dict):
        content = body["choices"][0]["message"].get("content")
        sample = redact_secrets(str(content or "").strip())[:120]
        return {
            "ok": True,
            "endpoint": endpoint,
            "model": clean_model,
            "thinking_mode": mode,
            "reasoning_tokens": _extract_reasoning_tokens(body),
            "key_source": key_source,
            "latency_ms": latency_ms,
            "status": status,
            "error": "",
            "sample": sample,
        }
    return {
        "ok": False,
        "endpoint": endpoint,
        "model": clean_model,
        "thinking_mode": mode,
        "reasoning_tokens": None,
        "key_source": key_source,
        "latency_ms": latency_ms,
        "status": status,
        "error": err or "request_failed",
        "sample": "",
    }
