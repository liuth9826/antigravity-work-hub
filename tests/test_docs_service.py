"""Self-contained tests for DocsService caching, classification, search, archive sync, and state.json concurrency."""

from __future__ import annotations

import concurrent.futures
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workhub.db import WorkHubDB, load_state_json, update_state_json
from workhub.docs_service import GENERIC_TITLE_RE, DocsService, _concise_summary_topic, classify_doc


class TestDocsService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.data_dir = self.base / "data"
        self.archive_dir = self.base / "archive"
        self.brain_dir = self.base / "brain"
        self.archive_dir.mkdir(parents=True)
        self.brain_dir.mkdir(parents=True)

        (self.archive_dir / "api_contract.md").write_text(
            "# Open API Contract\n\n## Endpoints\n\n- GET /v1/tasks\n",
            encoding="utf-8",
        )
        (self.archive_dir / "demo_roadmap.html").write_text(
            "<!doctype html><html><head><title>Demo Roadmap</title></head><body><h1>Demo</h1></body></html>",
            encoding="utf-8",
        )
        conv_dir = self.brain_dir / "conv1234-5678-90ab-cdef-111111111111"
        conv_dir.mkdir(parents=True)
        (conv_dir / "learning_proposal.md").write_text(
            "# Learning Proposal\n\n## Guardrails\n\n- Add retry cap for webhook delivery\n",
            encoding="utf-8",
        )
        (conv_dir / "learning_proposal.md.metadata.json").write_text(
            json.dumps({"summary": "Proposal from /learn to standardize webhook retry handling."}, ensure_ascii=False),
            encoding="utf-8",
        )
        (conv_dir / "notes.md").write_text(
            "# Delivery Notes\n\n## Summary\n\nImplemented exponential webhook retry with jitter.\n",
            encoding="utf-8",
        )

        self._patches = [
            mock.patch("workhub.docs_service.ARCHIVE_DIR", self.archive_dir),
            mock.patch("workhub.docs_service.BRAIN_DIR", self.brain_dir),
        ]
        for p in self._patches:
            p.start()

        self.db = WorkHubDB(self.data_dir)
        self.docs = DocsService(self.data_dir, self.db)

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self.tmp.cleanup()

    def test_cached_second_scan_fast(self) -> None:
        d1 = self.docs.discover_docs(include_hidden=True)
        self.assertEqual(d1["stats"]["totalFiles"], 4)
        t0 = time.perf_counter()
        d2 = self.docs.discover_docs(include_hidden=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertEqual(d1["stats"]["totalFiles"], d2["stats"]["totalFiles"])
        self.assertLess(elapsed_ms, 80.0)

    def test_classification_distinguishes_doc_roadmap_and_learning(self) -> None:
        self.assertEqual(classify_doc(self.archive_dir / "api_contract.md", "archive"), "doc")
        self.assertEqual(classify_doc(self.archive_dir / "demo_roadmap.html", "archive"), "roadmap")
        self.assertEqual(classify_doc(self.brain_dir / "c1" / "learning_proposal.md", "conversation"), "learning")
        data = self.docs.discover_docs(include_hidden=True)
        by_name = {x["filename"]: x for x in data["items"]}
        self.assertEqual(by_name["api_contract.md"]["category"], "doc")
        self.assertEqual(by_name["demo_roadmap.html"]["category"], "roadmap")
        self.assertEqual(by_name["learning_proposal.md"]["category"], "learning")

    def test_learn_generic_titles_expanded(self) -> None:
        for sample in ("学习沉淀提案（/learn）", "/learn 经验沉淀提案", "规则沉淀提案", "Learning Proposal"):
            self.assertIsNotNone(GENERIC_TITLE_RE.match(sample), f"should match generic title: {sample}")
        topic = _concise_summary_topic("提出 3 项基于本次排查的鉴权规范。其余补充说明")
        self.assertNotIn("提出 3 项", topic)
        data = self.docs.discover_docs(include_hidden=True)
        learn_items = [x for x in data["items"] if x["category"] == "learning"]
        self.assertEqual(len(learn_items), 1)
        self.assertNotEqual(learn_items[0]["title"], "Learning Proposal")
        self.assertIn("webhook retry", learn_items[0]["title"].lower())

    def test_full_text_search_returns_snippets(self) -> None:
        self.docs.discover_docs(include_hidden=True)
        res = self.docs.search_docs("webhook")
        self.assertGreaterEqual(res["total"], 1)
        self.assertTrue(any("snippet" in r and "webhook" in r["snippet"].lower() for r in res["results"]))

    def test_is_allowed_path_blocks_outside_and_skipped_dirs(self) -> None:
        outside = self.base / "secret.md"
        outside.write_text("# Secret\n", encoding="utf-8")
        self.assertFalse(self.docs.is_allowed_path(outside))

        skipped = self.brain_dir / "conv1234-5678-90ab-cdef-111111111111" / "scratch" / "tmp.md"
        skipped.parent.mkdir(parents=True)
        skipped.write_text("# Scratch\n", encoding="utf-8")
        self.assertFalse(self.docs.is_allowed_path(skipped))

        allowed = self.archive_dir / "api_contract.md"
        self.assertTrue(self.docs.is_allowed_path(allowed))

    def test_sync_archive_copies_roadmap_only_and_writes_manifest(self) -> None:
        conv_rm = self.brain_dir / "conv1234-5678-90ab-cdef-111111111111" / "feature_roadmap.html"
        conv_rm.write_text(
            "<!doctype html><html><head><title>Feature Roadmap</title></head><body><h1>Feature</h1></body></html>",
            encoding="utf-8",
        )
        res = self.docs.sync_archive()
        self.assertTrue((self.archive_dir / "feature_roadmap.html").is_file())
        self.assertTrue(any(c["filename"] == "feature_roadmap.html" and c["action"] == "created" for c in res["copied"]))
        manifest = json.loads((self.archive_dir / "manifest.json").read_text(encoding="utf-8"))
        filenames = {r["filename"] for r in manifest["roadmaps"]}
        self.assertIn("demo_roadmap.html", filenames)
        self.assertIn("feature_roadmap.html", filenames)
        self.assertNotIn("api_contract.md", filenames)

    def test_state_json_16_thread_concurrent_updates(self) -> None:
        def worker(i: int) -> None:
            def mutate(st: dict) -> None:
                st.setdefault("storage", {}).setdefault("concurrency", {})[f"k{i}"] = str(i)

            update_state_json(self.data_dir, mutate)

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            futs = [pool.submit(worker, i) for i in range(64)]
            for f in futs:
                f.result()

        st = load_state_json(self.data_dir)
        saved = st["storage"]["concurrency"]
        self.assertEqual(len(saved), 64)
        self.assertEqual(saved["k63"], "63")


if __name__ == "__main__":
    unittest.main(verbosity=2)
