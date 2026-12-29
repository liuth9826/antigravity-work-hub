"""Cached document discovery, classification, full-text search, and manifest sync."""

from __future__ import annotations

import datetime as dt
import hashlib
import html as html_lib
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from .db import WorkHubDB, file_lock, load_state_json, now_iso, update_state_json
from .paths import ARCHIVE_DIR, BRAIN_DIR

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_EXTRA_FILES = 500
MAX_PLAIN_TEXT_BYTES = 128 * 1024

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".next",
    ".system_generated",
    "scratch",
    "browser_sandbox",
    "browser_evidence",
    "tempmediaStorage",
    ".user_uploaded",
}

HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
HTML_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
HTML_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style|noscript)\b[^>]*>.*?</(?:script|style|noscript)>", re.IGNORECASE | re.DOTALL)
HTML_TAG_RE = re.compile(r"<[^>]+>")
MD_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)
MD_H2_RE = re.compile(r"^\s*##\s+(.+?)\s*$", re.MULTILINE)
MD_BULLET_RE = re.compile(r"^\s*[-*+]\s+(.+?)\s*$", re.MULTILINE)
ROADMAP_NAME_RE = re.compile(r"roadmap", re.IGNORECASE)

CATEGORY_LABELS = {
    "roadmap": "Roadmap",
    "doc": "文档",
    "learning": "沉淀提案",
}

GENERIC_PER_CONV_STEMS = {
    "learning_proposal",
    "implementation_plan",
    "task",
    "walkthrough",
    "plan",
    "report",
    "summary",
    "notes",
    "readme",
    "architecture_diagram",
    "workflow_diagram",
    "design",
    "spec",
}

GENERIC_TITLE_RE = re.compile(
    r"^(?:/?learn\s*)?(?:learning\s+proposal|(?:持久化|规则|行为|学习|经验|工作流)?(?:改进|方案|规范)?(?:沉淀)?提案|implementation\s+plan|实施计划)(?:\s*[（(].*?[)）])?\s*$",
    re.IGNORECASE,
)

SUMMARY_PREFIX_RE = re.compile(
    r"^(?:"
    r"learning\s+proposal\s*[:：]|"
    r"proposal\s+from\s+/?learn\s+(?:to\s+(?:update\s+)?)?|"
    r"/?learn\s*(?:规则|行为|学习|经验|持久化|沉淀|改进|方案){1,8}提案?(?:\s*[（(][^）)]*[）)])?\s*[:：]?|"
    r"提出\s*\d+\s*项基于本次|"
    r"基于本次[^\s，。:：]{0,12}[，、:：]\s*|"
    r"proposed\s+updates?\s+to\s+|"
    r"proposal\s+to\s+|"
    r"(?:学习|经验|规则|行为|持久化)?(?:改进|方案)?沉淀提案(?:\s*[（(][^）)]*[）)])?\s*[:：]?"
    r")\s*",
    re.IGNORECASE,
)


def is_doc_filename(fname: str) -> bool:
    if fname.startswith("."):
        return False
    low = fname.lower()
    if low.endswith(".metadata.json") or ".resolved" in low:
        return False
    return low.endswith(".html") or low.endswith(".md")


def scan_roots(
    state: dict[str, Any],
    *,
    archive_dir: Path | None = None,
    brain_dir: Path | None = None,
) -> list[tuple[str, Path, int]]:
    arch = ARCHIVE_DIR if archive_dir is None else Path(archive_dir)
    brain = BRAIN_DIR if brain_dir is None else Path(brain_dir)
    roots: list[tuple[str, Path, int]] = [
        ("archive", arch, 2),
        ("conversation", brain, 2),
    ]
    seen = {arch.resolve(strict=False), brain.resolve(strict=False)}
    for raw_dir in state.get("extra_dirs", []):
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            continue
        p = Path(os.path.expanduser(raw_dir.strip())).resolve(strict=False)
        if p in seen:
            continue
        seen.add(p)
        roots.append(("extra", p, 3))
    return roots


def _iter_doc_files(root: Path, max_depth: int, max_files: int | None = None) -> list[Path]:
    if not root.exists() or not root.is_dir():
        return []
    found: list[Path] = []
    root_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        depth = len(cur.parts) - root_depth
        if depth >= max_depth:
            dirnames[:] = []
        else:
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in filenames:
            if not is_doc_filename(fname):
                continue
            found.append(cur / fname)
            if max_files is not None and len(found) >= max_files:
                return found
    return found


def classify_doc(path: Path, source: str) -> str:
    """Classify a document as 'learning', 'roadmap', or 'doc'."""
    stem_low = path.stem.lower()
    if stem_low == "learning_proposal" or stem_low.startswith("learning_proposal_"):
        return "learning"
    if ROADMAP_NAME_RE.search(path.name):
        return "roadmap"
    if source == "archive" and path.suffix.lower() == ".html":
        return "roadmap"
    return "doc"


def _clean_md_inline(text: str) -> str:
    t = re.sub(r"`([^`]+)`", r"\1", text)
    t = re.sub(r"\*\*([^*]+)\*\*", r"\1", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _concise_summary_topic(summary: str, max_len: int = 38) -> str:
    cleaned = SUMMARY_PREFIX_RE.sub("", summary).strip()
    cleaned = re.split(r"[。\n；;]", cleaned, maxsplit=1)[0].strip()
    cleaned = re.sub(r"^[：:\-\s]+", "", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ，,、:：-/") + "..."
    return cleaned


def _extract_plain_text(path: Path, raw_text: str) -> str:
    if path.suffix.lower() == ".html":
        cleaned = HTML_SCRIPT_STYLE_RE.sub(" ", raw_text)
        cleaned = HTML_TAG_RE.sub(" ", cleaned)
        cleaned = html_lib.unescape(cleaned)
    else:
        cleaned = raw_text
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > MAX_PLAIN_TEXT_BYTES:
        cleaned = cleaned[:MAX_PLAIN_TEXT_BYTES]
    return cleaned


def _extract_meta_and_text(path: Path, source: str) -> tuple[str, str, str, str]:
    title = path.stem.replace("_", " ").replace("-", " ").strip()
    summary = ""
    meta_path = Path(str(path) + ".metadata.json")
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(meta, dict):
                summary = str(meta.get("summary") or meta.get("Summary") or "").strip()
        except Exception:
            pass
    raw_text = ""
    try:
        raw_bytes = path.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()[:12]
        raw_text = raw_bytes[: MAX_FILE_BYTES].decode("utf-8", errors="replace")
    except Exception:
        sha = ""
    head = raw_text[:65536]
    if path.suffix.lower() == ".html":
        m = HTML_TITLE_RE.search(head)
        cleaned = re.sub(r"\s+", " ", html_lib.unescape(m.group(1))).strip() if m else ""
        if not cleaned:
            h1m = HTML_H1_RE.search(head)
            if h1m:
                cleaned = re.sub(r"\s+", " ", html_lib.unescape(HTML_TAG_RE.sub(" ", h1m.group(1)))).strip()
        if cleaned:
            title = cleaned
    else:
        m = MD_H1_RE.search(head)
        if m:
            cleaned = _clean_md_inline(m.group(1))
            if cleaned:
                title = cleaned
        if not summary:
            h2m = MD_H2_RE.search(head)
            if h2m:
                cand = _clean_md_inline(h2m.group(1))
                cand = re.sub(r"^(?:[一二三四五六七八九十\d]+[、.．\s]+)", "", cand).strip()
                if cand and cand not in ("背景", "概述", "目标", "总结"):
                    summary = cand
            if not summary:
                bm = MD_BULLET_RE.search(head)
                if bm:
                    summary = _clean_md_inline(bm.group(1))

    if GENERIC_TITLE_RE.match(title):
        topic = _concise_summary_topic(summary)
        if not topic and path.suffix.lower() == ".md":
            h2_all = [_clean_md_inline(x) for x in MD_H2_RE.findall(head)]
            for cand in h2_all:
                cand = re.sub(r"^(?:[一二三四五六七八九十\d]+[、.．\s]+)", "", cand).strip()
                if cand and not GENERIC_TITLE_RE.match(cand) and len(cand) >= 4:
                    topic = _concise_summary_topic(cand)
                    break
        if topic:
            is_learn = "learning" in path.stem.lower() or "learn" in title.lower() or "提案" in title
            prefix = "沉淀提案" if is_learn else title
            title = f"{prefix} · {topic}"
    if len(summary) > 180:
        summary = summary[:177] + "..."
    plain_text = _extract_plain_text(path, raw_text)
    return sha, title, summary, plain_text


def topic_key(path: Path, source: str = "", conv_id: str = "", category: str = "roadmap") -> str:
    stem = path.stem.lower().strip()
    if category != "roadmap" and source == "conversation" and conv_id and stem in GENERIC_PER_CONV_STEMS:
        return f"{stem}@{conv_id[:8]}"
    return stem


def _source_label(source: str, path: Path, *, brain_dir: Path | None = None) -> tuple[str, str]:
    brain = BRAIN_DIR if brain_dir is None else Path(brain_dir)
    if source == "archive":
        return "归档目录", "archive"
    if source == "conversation":
        try:
            rel = path.relative_to(brain)
            conv_id = rel.parts[0] if rel.parts else ""
        except Exception:
            conv_id = ""
        return (f"会话 {conv_id[:8]}" if conv_id else "历史会话"), conv_id
    return path.parent.name, str(path.parent)


def format_mtime(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


class DocsService:
    """Cached document indexing, search, and archive syncing."""

    def __init__(
        self,
        data_dir: Path,
        db: WorkHubDB,
        *,
        archive_dir: Path | None = None,
        brain_dir: Path | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.db = db
        self.archive_dir = ARCHIVE_DIR if archive_dir is None else Path(archive_dir)
        self.brain_dir = BRAIN_DIR if brain_dir is None else Path(brain_dir)
        self._mem_cache: dict[str, dict[str, Any]] = {}
        self._hydrated = False

    def _ensure_hydrated(self) -> None:
        if not self._hydrated:
            try:
                self._mem_cache = self.db.get_doc_cache_map()
            except Exception:
                self._mem_cache = {}
            self._hydrated = True

    def _get_or_index(self, p: Path, rp: str, st: os.stat_result, source: str) -> dict[str, Any]:
        self._ensure_hydrated()
        mtime_ns = int(st.st_mtime_ns)
        size_bytes = int(st.st_size)
        cat = classify_doc(p, source)
        cached = self._mem_cache.get(rp)
        if (
            cached
            and int(cached.get("mtime_ns", -1)) == mtime_ns
            and int(cached.get("size_bytes", -1)) == size_bytes
            and cached.get("category") == cat
        ):
            return cached
        sha, title, summary, plain_text = _extract_meta_and_text(p, source)
        entry = {
            "path": rp,
            "mtime_ns": mtime_ns,
            "size_bytes": size_bytes,
            "sha256_short": sha,
            "title": title,
            "summary": summary,
            "category": cat,
            "plain_text": plain_text,
        }
        self._mem_cache[rp] = entry
        return entry

    def discover_docs(self, include_hidden: bool = True, category: str | None = None) -> dict[str, Any]:
        state = load_state_json(self.data_dir)
        pinned_set = set(state.get("pinned", []))
        hidden_set = set(state.get("hidden", []))
        storage_map = state.get("storage", {})

        groups: dict[str, list[dict[str, Any]]] = {}
        seen_paths: set[str] = set()
        dirty_entries: list[dict[str, Any]] = []
        self._ensure_hydrated()

        for source, root, max_depth in scan_roots(state, archive_dir=self.archive_dir, brain_dir=self.brain_dir):
            max_files = MAX_EXTRA_FILES if source == "extra" else None
            for p in _iter_doc_files(root, max_depth, max_files=max_files):
                try:
                    rp = str(p.resolve())
                    if rp in seen_paths:
                        continue
                    seen_paths.add(rp)
                    st = p.stat()
                except OSError:
                    continue
                prev = self._mem_cache.get(rp)
                cat = classify_doc(p, source)
                is_hit = bool(
                    prev
                    and int(prev.get("mtime_ns", -1)) == int(st.st_mtime_ns)
                    and int(prev.get("size_bytes", -1)) == int(st.st_size)
                    and prev.get("category") == cat
                )
                entry = self._get_or_index(p, rp, st, source)
                if not is_hit:
                    dirty_entries.append(entry)
                label, conv_id = _source_label(source, p, brain_dir=self.brain_dir)
                key = topic_key(p, source=source, conv_id=conv_id, category=cat)
                ext = p.suffix.lower().lstrip(".")
                groups.setdefault(key, []).append(
                    {
                        "path": rp,
                        "filename": p.name,
                        "title": entry["title"],
                        "summary": entry["summary"],
                        "ext": ext,
                        "category": cat,
                        "categoryLabel": CATEGORY_LABELS.get(cat, "文档"),
                        "source": source,
                        "sourceLabel": label,
                        "conversationId": conv_id if source == "conversation" else "",
                        "sizeBytes": st.st_size,
                        "mtime": st.st_mtime,
                        "mtimeText": format_mtime(st.st_mtime),
                        "hash": entry["sha256_short"],
                    }
                )

        if dirty_entries:
            try:
                self.db.upsert_doc_cache_batch(dirty_entries)
            except Exception:
                pass

        all_items: list[dict[str, Any]] = []
        total_files = 0
        for key, versions in groups.items():
            versions.sort(
                key=lambda v: (v["mtime"], 1 if v["source"] == "archive" else 0),
                reverse=True,
            )
            total_files += len(versions)
            latest = versions[0]
            is_hidden = key in hidden_set
            is_archived = any(v["source"] == "archive" for v in versions)
            saved_keys = list((storage_map.get(key) or {}).keys())

            # Collapse identical-content copies while preserving metadata and mirror sources.
            by_hash: dict[str, list[dict[str, Any]]] = {}
            seen_hashes: set[str] = set()
            version_list: list[dict[str, Any]] = []
            for idx, v in enumerate(versions):
                h = v["hash"]
                dup_of_newer = bool(h and h in seen_hashes)
                if h:
                    seen_hashes.add(h)
                    by_hash.setdefault(h, []).append(v)
                version_list.append({**v, "isLatest": idx == 0, "sameAsNewer": dup_of_newer, "mirrorSources": []})

            for v in version_list:
                h = v["hash"]
                if h and not v["sameAsNewer"]:
                    mirrors = [x["sourceLabel"] for x in by_hash.get(h, []) if x["path"] != v["path"]]
                    v["mirrorSources"] = mirrors

            unique_count = sum(1 for v in version_list if not v["sameAsNewer"])
            cat = "roadmap" if any(v["category"] == "roadmap" for v in versions) else latest["category"]
            all_conv_ids = sorted({v["conversationId"] for v in versions if v["conversationId"]})
            all_items.append(
                {
                    "key": key,
                    "title": latest["title"],
                    "summary": latest["summary"],
                    "ext": latest["ext"],
                    "category": cat,
                    "categoryLabel": CATEGORY_LABELS.get(cat, "文档"),
                    "filename": latest["filename"],
                    "latestPath": latest["path"],
                    "latestSource": latest["source"],
                    "latestSourceLabel": latest["sourceLabel"],
                    "conversationId": latest["conversationId"],
                    "conversationIds": all_conv_ids,
                    "mtime": latest["mtime"],
                    "mtimeText": latest["mtimeText"],
                    "sizeBytes": latest["sizeBytes"],
                    "versionCount": len(version_list),
                    "uniqueVersionCount": unique_count,
                    "isArchived": is_archived,
                    "isPinned": key in pinned_set,
                    "isHidden": is_hidden,
                    "savedStateKeys": saved_keys,
                    "versions": version_list,
                }
            )

        visible_all = [x for x in all_items if not x["isHidden"]]
        cat_filter = category.strip().lower() if isinstance(category, str) and category.strip() else None
        items = [
            x
            for x in all_items
            if (include_hidden or not x["isHidden"])
            and (not cat_filter or cat_filter == "all" or x["category"] == cat_filter)
        ]
        items.sort(key=lambda x: (0 if x["isPinned"] else 1, -x["mtime"]))

        return {
            "items": items,
            "stats": {
                "totalTopics": len(all_items),
                "visibleCount": len(visible_all),
                "totalFiles": total_files,
                "roadmapCount": sum(1 for x in visible_all if x["category"] == "roadmap"),
                "docCount": sum(1 for x in visible_all if x["category"] == "doc"),
                "learningCount": sum(1 for x in visible_all if x["category"] == "learning"),
                "archivedCount": sum(1 for x in visible_all if x["isArchived"] and x["category"] == "roadmap"),
                "htmlCount": sum(1 for x in visible_all if x["ext"] == "html"),
                "mdCount": sum(1 for x in visible_all if x["ext"] == "md"),
                "hiddenCount": sum(1 for x in all_items if x["isHidden"]),
            },
            "archiveDir": str(self.archive_dir),
            "brainDir": str(self.brain_dir),
            "extraDirs": state.get("extra_dirs", []),
            "lastSync": state.get("last_sync"),
            "scannedAt": now_iso(),
        }

    def search_docs(self, query: str, category: str | None = None, limit: int = 30) -> dict[str, Any]:
        q = (query or "").strip()
        if not q:
            return {"query": "", "total": 0, "results": []}
        q_low = q.lower()
        data = self.discover_docs(include_hidden=False, category=category)
        results: list[dict[str, Any]] = []
        for item in data["items"]:
            cached = self._mem_cache.get(item["latestPath"]) or {}
            text = str(cached.get("plain_text") or "")
            hay = f"{item['title']} {item['filename']} {item['summary']} {text}"
            hay_low = hay.lower()
            count = hay_low.count(q_low)
            if count <= 0:
                continue
            snippet = ""
            idx_body = text.lower().find(q_low)
            if idx_body >= 0:
                start = max(0, idx_body - 45)
                end = min(len(text), idx_body + len(q) + 65)
                snippet = ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")
            else:
                snippet = item["summary"] or item["title"]
            results.append(
                {
                    "key": item["key"],
                    "title": item["title"],
                    "filename": item["filename"],
                    "category": item["category"],
                    "categoryLabel": item["categoryLabel"],
                    "ext": item["ext"],
                    "matchCount": count,
                    "snippet": snippet,
                    "latestPath": item["latestPath"],
                    "mtimeText": item["mtimeText"],
                }
            )
        results.sort(key=lambda r: (-r["matchCount"], r["title"]))
        return {
            "query": q,
            "total": len(results),
            "results": results[: max(1, min(limit, 100))],
        }

    def is_allowed_path(self, target: Path) -> bool:
        state = load_state_json(self.data_dir)
        try:
            resolved = target.resolve(strict=True)
        except OSError:
            return False
        if not resolved.is_file() or not is_doc_filename(resolved.name):
            return False
        for _, root, _ in scan_roots(state, archive_dir=self.archive_dir, brain_dir=self.brain_dir):
            try:
                rr = root.resolve(strict=False)
                if rr not in resolved.parents:
                    continue
                rel = resolved.relative_to(rr)
                if any(part in SKIP_DIRS for part in rel.parts[:-1]):
                    return False
                return True
            except Exception:
                continue
        return False

    def get_doc_content(self, path: str, key: str | None = None) -> dict[str, Any]:
        target = Path(path)
        if not self.is_allowed_path(target):
            return {"error": "文件不在允许的文档目录中或已不存在。"}
        st = target.stat()
        if st.st_size > MAX_FILE_BYTES:
            return {"error": f"文件过大（{st.st_size / (1024*1024):.1f} MB），超过预览上限。"}
        content = target.read_text(encoding="utf-8", errors="replace")
        rk = (key or topic_key(target)).lower().strip()
        state = load_state_json(self.data_dir)
        saved = state.get("storage", {}).get(rk, {})
        return {
            "path": str(target.resolve()),
            "key": rk,
            "ext": target.suffix.lower().lstrip("."),
            "content": content,
            "sizeBytes": st.st_size,
            "mtime": st.st_mtime,
            "mtimeText": format_mtime(st.st_mtime),
            "storage": saved if isinstance(saved, dict) else {},
        }

    def sync_archive(self) -> dict[str, Any]:
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        data = self.discover_docs(include_hidden=False, category="roadmap")
        copied: list[dict[str, str]] = []
        skipped: list[dict[str, str]] = []
        manifest_items: list[dict[str, Any]] = []

        with file_lock(self.archive_dir / ".manifest.lock", exclusive=True):
            for item in data["items"]:
                if item["category"] != "roadmap":
                    continue
                src = Path(item["latestPath"])
                dst = self.archive_dir / item["filename"]
                if src.resolve() == dst.resolve(strict=False):
                    skipped.append({"key": item["key"], "filename": item["filename"], "reason": "已在归档目录"})
                elif dst.exists():
                    src_hash = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
                    dst_hash = hashlib.sha256(dst.read_bytes()).hexdigest()[:12]
                    if src_hash == dst_hash:
                        skipped.append({"key": item["key"], "filename": item["filename"], "reason": "内容一致"})
                    elif src.stat().st_mtime >= dst.stat().st_mtime:
                        tmp = dst.with_suffix(dst.suffix + ".tmp")
                        shutil.copy2(src, tmp)
                        os.replace(tmp, dst)
                        copied.append({"key": item["key"], "filename": item["filename"], "action": "updated"})
                    else:
                        skipped.append({"key": item["key"], "filename": item["filename"], "reason": "归档版更新"})
                else:
                    tmp = dst.with_suffix(dst.suffix + ".tmp")
                    shutil.copy2(src, tmp)
                    os.replace(tmp, dst)
                    copied.append({"key": item["key"], "filename": item["filename"], "action": "created"})

                manifest_items.append(
                    {
                        "key": item["key"],
                        "title": item["title"],
                        "filename": item["filename"],
                        "ext": item["ext"],
                        "sourcePath": str(src),
                        "archivePath": str(dst),
                        "updatedAt": item["mtimeText"],
                        "versionCount": item["uniqueVersionCount"],
                        "summary": item["summary"],
                    }
                )

            manifest = {
                "updatedAt": now_iso(),
                "archiveDir": str(self.archive_dir),
                "total": len(manifest_items),
                "roadmaps": manifest_items,
            }
            mpath = self.archive_dir / "manifest.json"
            mtmp = mpath.with_suffix(".json.tmp")
            mtmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(mtmp, mpath)

        update_state_json(self.data_dir, lambda st: st.__setitem__("last_sync", manifest["updatedAt"]))
        return {
            "archiveDir": str(self.archive_dir),
            "copied": copied,
            "skipped": skipped,
            "total": len(manifest_items),
            "syncedAt": manifest["updatedAt"],
        }
