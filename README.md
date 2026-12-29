# Work Hub

Work Hub is a local Antigravity plugin (`roadmap-hub`) that combines a 4-bucket conversation inbox, automatic native sidebar title sync, and a cached Roadmap and Markdown viewer.

## Features

- **4-bucket triage inbox**: Groups active conversations into `needs_you`, `in_progress`, `review`, and `archivable` using deterministic state rules over hook payloads, `transcript.jsonl`, and local annotations.
- **Zero-quota sidebar sync**: Lifecycle hooks write pending title updates to `workhub.db`, and a local `command` Plugin Sidecar (`sidecars/workhub-sync`) flushes them to `ConversationService` every 0.25 seconds without invoking any model.
- **Minimal Plan B sidebar prefixes**: Leaves `in_progress`, `review`, and `archivable` titles clean; prepends full-width PingFang-compatible prefixes only when you need to intervene (`● 出错`, `◆ 待拍板`, `◆ 待确认`).
- **Cached Docs and Roadmap center**: Indexes `~/roadmaps/` and Antigravity session artifacts in SQLite with SHA-256 content hashes, full-text search, cross-hidden-tab search inside HTML iframes, and local Tailwind injection with zero external network requests.
- **Optional OpenAI-compatible titling**: Generates concise Chinese core titles and task summaries via any OpenAI-compatible `/chat/completions` endpoint with secret redaction and manual-edit locks.

## Prerequisites

- Python 3.10 or later with `mcp>=1.0.0` (`pip install -r requirements.txt`).
- Antigravity App (the `sidecars/workhub-sync` background worker runs in the Antigravity App; CLI sessions still record hook state in SQLite).
- Node.js 18 or later only if you rebuild `ui/dist/app.html` from `ui/src/`.

## Install

Install from a local clone or Git repository:

```bash
agy plugin install <path-or-repo-url>
```

Or copy this directory into `~/.gemini/config/plugins/roadmap-hub` and enable `roadmap-hub` in `~/.gemini/config/config.json`.

The launcher scripts under `bin/` resolve `python3` automatically. Set `WORKHUB_PYTHON=/path/to/python3` to override the interpreter.

## Optional AI title setup

Work Hub works without an API key (using local rule-based fallback titles). To enable AI titles and summaries:

- **macOS Keychain** (recommended on macOS):

  ```bash
  ./bin/workhub-ctl config-llm --base-url https://api.deepseek.com/v1 --model deepseek-chat --set-key --test
  ```

- **Environment variable** (Linux, Windows, or custom shells):

  Set `WORK_HUB_LLM_API_KEY` or `DEEPSEEK_API_KEY` in the environment, then configure the endpoint and model with `./bin/workhub-ctl config-llm --base-url ... --model ... --test`.

The default thinking mode is `auto`. Pass `--thinking disabled` for faster title generation, or `--thinking max` if your model supports extended reasoning.

## Verify

Run the full test suite, desensitization check, and plugin validator from the repository root:

```bash
sh -n bin/_python.sh bin/workhub-hook bin/workhub-sidecar bin/roadmap-hub-server bin/workhub-ctl
python3 -m unittest discover -s tests -p "test_*.py" -v
node tests/test_frontend.mjs
python3 scripts/check_desensitized.py
agy plugin validate . --json
```

To rebuild the single-file UI bundle after editing `ui/src/`:

```bash
cd ui && npm ci && node build.mjs
```

## Security and privacy

- `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` stay strictly in process memory and are never logged or written to disk.
- Environment probe entries in `meta` store booleans and HTTP status codes only.
- Outbound LLM requests redact bearer tokens, API keys, passwords, URL credentials, and PEM blocks before leaving the process.
- Sandboxed HTML previews bind `localStorage` persistence to the owning iframe's `roadmapKey` and verify `ev.source` on `postMessage` handlers.
- Manual sidebar renames lock the core title so Work Hub never overwrites a title you edited yourself.

## License

MIT. See [LICENSE](LICENSE).
