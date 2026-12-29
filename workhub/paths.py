"""Canonical filesystem paths for Work Hub."""

from __future__ import annotations

import os
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
HOME = Path.home()
BRAIN_DIR = HOME / ".gemini" / "antigravity" / "brain"
CLI_BRAIN_DIR = HOME / ".gemini" / "antigravity-cli" / "brain"
ARCHIVE_DIR = HOME / "roadmaps"
PROJECTS_DIR = HOME / ".gemini" / "config" / "projects"
AGY_SUMMARIES_DB = HOME / ".gemini" / "antigravity" / "conversation_summaries.db"
AGY_ANNOTATIONS_DIR = HOME / ".gemini" / "antigravity" / "annotations"
VENDOR_TAILWIND_PATH = PLUGIN_ROOT / "ui" / "vendor" / "tailwindcss.min.js"
VENDOR_TAILWIND_SHA_PATH = PLUGIN_ROOT / "ui" / "vendor" / "tailwindcss.sha256"
TAILWIND_ALLOWLIST_URL = "https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"

DEFAULT_DATA_DIR = Path(
    os.environ.get("ROADMAP_HUB_DATA_DIR")
    or (HOME / ".gemini" / "antigravity" / "plugin_data" / "roadmap-hub")
)


def resolve_data_dir(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve(strict=False)
    env_dir = os.environ.get("ROADMAP_HUB_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve(strict=False)
    return DEFAULT_DATA_DIR.resolve(strict=False)
