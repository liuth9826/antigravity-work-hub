#!/bin/sh
# Portable POSIX Python 3 resolver for Work Hub entrypoints.
# Honors WORKHUB_PYTHON first; when WORKHUB_REQUIRE_MCP=1 prefers an interpreter with `mcp`.

resolve_workhub_python() {
  if [ -n "${WORKHUB_PYTHON:-}" ] && [ -x "$WORKHUB_PYTHON" ]; then
    printf '%s\n' "$WORKHUB_PYTHON"
    return 0
  fi

  _wh_first=""
  _wh_check_cand() {
    _wh_cand="$1"
    [ -n "$_wh_cand" ] && [ -x "$_wh_cand" ] || return 1
    if [ -z "$_wh_first" ]; then
      _wh_first="$_wh_cand"
    fi
    if [ "${WORKHUB_REQUIRE_MCP:-0}" = "1" ]; then
      if "$_wh_cand" -c "import mcp" >/dev/null 2>&1; then
        printf '%s\n' "$_wh_cand"
        return 0
      fi
      return 1
    fi
    printf '%s\n' "$_wh_cand"
    return 0
  }

  _wh_path_py="$(command -v python3 2>/dev/null || true)"
  if _wh_check_cand "$_wh_path_py"; then
    return 0
  fi

  for _wh_cand in \
    /opt/homebrew/bin/python3 \
    /usr/local/bin/python3 \
    /opt/*/bin/python3 \
    "${HOME:-}/miniconda3/bin/python3" \
    "${HOME:-}/anaconda3/bin/python3" \
    "${HOME:-}/.local/bin/python3"
  do
    if _wh_check_cand "$_wh_cand"; then
      return 0
    fi
  done

  if [ -n "$_wh_first" ]; then
    printf '%s\n' "$_wh_first"
    return 0
  fi

  return 1
}
