import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "prepare_data"))

import convert_all_to_md  # noqa: E402
import download_files  # noqa: E402
import extract_links  # noqa: E402
import extract_zips  # noqa: E402
import ingest  # noqa: E402
import scheduler  # noqa: E402
import sync_state  # noqa: E402


def make_decision_xml(doknr, title="Test Urteil", text="Entscheidungstext", datum="20250110"):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <dokument>
        <doknr>{doknr}</doknr>
        <ecli>ECLI:DE:BGH:2025:{doknr}</ecli>
        <gertyp>BGH</gertyp>
        <gerort/>
        <spruchkoerper>1. Zivilsenat</spruchkoerper>
        <entsch-datum>{datum}</entsch-datum>
        <aktenzeichen>I ZR 1/25</aktenzeichen>
        <doktyp>Urteil</doktyp>
        <norm>§ 823 BGB</norm>
        <titelzeile><p>{title}</p></titelzeile>
        <gruende><p>{text}</p></gruende>
        <identifier>http://www.rechtsprechung-im-internet.de/jportal/?docid=jb-{doknr}</identifier>
    </dokument>"""


def make_zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def make_toc_xml(items):
    lines = ["<?xml version='1.0' encoding='UTF-8'?>", "<items>"]
    for item_id, modified in items:
        lines.append(
            f"<item>"
            f"<link>http://www.rechtsprechung-im-internet.de/jportal/docs/bsjrs/{item_id}.zip</link>"
            f"<modified>{modified}</modified>"
            f"</item>"
        )
    lines.append("</items>")
    return "\n".join(lines)


class FakeIndicesClient:
    def __init__(self):
        self.indices = {}  # index_name -> mapping_version
        self.aliases = {}  # alias_name -> set(index_names)
        self.settings = {}
        self.refreshed = []

    def exists(self, index):
        return index in self.indices or index in self.aliases

    def exists_alias(self, name):
        return name in self.aliases and bool(self.aliases[name])

    def get_alias(self, name):
        return {idx: {"aliases": {name: {}}} for idx in self.aliases[name]}

    def create(self, index, body):
        version = body["mappings"]["_meta"]["mapping_version"]
        self.indices[index] = version

    def delete(self, index):
        self.indices.pop(index, None)
        for alias_set in self.aliases.values():
            alias_set.discard(index)

    def put_alias(self, index, name):
        self.aliases.setdefault(name, set()).add(index)

    def update_aliases(self, body):
        for action in body["actions"]:
            if "remove" in action:
                self.aliases.get(action["remove"]["alias"], set()).discard(action["remove"]["index"])
            if "add" in action:
                self.aliases.setdefault(action["add"]["alias"], set()).add(action["add"]["index"])

    def get_mapping(self, index):
        return {index: {"mappings": {"_meta": {"mapping_version": self.indices[index]}}}}

    def put_settings(self, index, body):
        self.settings[index] = body

    def refresh(self, index):
        self.refreshed.append(index)


class FakeOpenSearchClient:
    def __init__(self):
        self.indices = FakeIndicesClient()
        self.docs = {}  # (index, id) -> doc
        self.fail_ids = set()

    def ping(self):
        return True

    def _resolve_indices(self, index):
        if index in self.indices.aliases:
            return list(self.indices.aliases[index])
        return [index]

    def count(self, index):
        targets = set(self._resolve_indices(index))
        return {"count": sum(1 for (idx, _) in self.docs if idx in targets)}

    def search(self, index, body, scroll=None):
        targets = set(self._resolve_indices(index))
        hits = [{"_id": doc_id} for (idx, doc_id) in self.docs if idx in targets]
        return {"_scroll_id": "scroll-1", "hits": {"hits": hits}}

    def scroll(self, scroll_id, scroll="2m"):
        return {"_scroll_id": scroll_id, "hits": {"hits": []}}

    def clear_scroll(self, scroll_id):
        return {"succeeded": True}


class FakeStreamingBulk:
    """Emulates opensearchpy.helpers.streaming_bulk against FakeOpenSearchClient."""

    def __call__(self, client, actions, **_kwargs):
        for action in actions:
            op = action.get("_op_type", "index")
            idx = action["_index"]
            doc_id = action["_id"]
            if op == "delete":
                existed = (idx, doc_id) in client.docs
                client.docs.pop((idx, doc_id), None)
                if existed:
                    yield True, {"delete": {"_id": doc_id, "status": 200, "result": "deleted"}}
                else:
                    yield False, {"delete": {"_id": doc_id, "status": 404, "result": "not_found"}}
            else:
                if doc_id in client.fail_ids:
                    yield False, {"index": {"_id": doc_id, "status": 400, "error": "simulated failure"}}
                else:
                    client.docs[(idx, doc_id)] = action["_source"]
                    yield True, {"index": {"_id": doc_id, "status": 201, "result": "created"}}


class TestUpdatePipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmp.name, "data")
        self.md_dir = os.path.join(self.tmp.name, "markdown")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.md_dir, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_toc_deletion_guard_blocks_truncated_toc(self):
        paths = sync_state.get_paths(self.data_dir, self.md_dir)
        conn = sync_state.open_state_db(paths["state_db"])
        try:
            initial = {
                f"jb-DOC{i:04d}": (f"https://example.invalid/jb-DOC{i:04d}.zip", "2026-01-01T00:00:00Z")
                for i in range(1200)
            }
            sync_state.sync_toc_items(conn, initial)

            # Truncated TOC dropping >10% must be rejected
            truncated = dict(list(initial.items())[:500])
            with self.assertRaises(ValueError):
                sync_state.sync_toc_items(conn, truncated)

            # Active count must remain intact
            count = conn.execute("SELECT COUNT(*) FROM items WHERE in_toc = 1").fetchone()[0]
            self.assertEqual(count, 1200)

            # Explicit override works
            stats = sync_state.sync_toc_items(conn, truncated, allow_large_deletion=True)
            self.assertEqual(stats["removed"], 700)
        finally:
            conn.close()

    def test_bootstrap_from_existing_disk_detects_missing_md_and_orphans(self):
        paths = sync_state.get_paths(self.data_dir, self.md_dir)
        os.makedirs(paths["download_dir"], exist_ok=True)
        os.makedirs(paths["extract_dir"], exist_ok=True)

        # Item A: fully present (zip + extracted + md + json)
        # Item B: zip + extracted, missing markdown (like the 235 previously failed docs)
        # Item ORPHAN: on disk, not in TOC
        for item_id in ("jb-A", "jb-B", "jb-ORPHAN"):
            with open(os.path.join(paths["download_dir"], f"{item_id}.zip"), "wb") as f:
                f.write(make_zip_bytes({f"{item_id}.xml": make_decision_xml(item_id[3:])}))
            ex_folder = os.path.join(paths["extract_dir"], item_id)
            os.makedirs(ex_folder, exist_ok=True)
            with open(os.path.join(ex_folder, f"{item_id}.xml"), "w", encoding="utf-8") as f:
                f.write(make_decision_xml(item_id[3:]))

        md_a = os.path.join(self.md_dir, "jb-A")
        os.makedirs(md_a, exist_ok=True)
        with open(os.path.join(md_a, "jb-A.md"), "w", encoding="utf-8") as f:
            f.write("# A")
        with open(os.path.join(md_a, "jb-A.json"), "w", encoding="utf-8") as f:
            json.dump({"doknr": "A"}, f)

        toc_xml = make_toc_xml([("jb-A", "2026-01-01T00:00:00Z"), ("jb-B", "2026-01-01T00:00:00Z")])
        with open(paths["toc_path"], "w", encoding="utf-8") as f:
            f.write(toc_xml)

        extract_links.sync_toc(data_dir=self.data_dir, markdown_dir=self.md_dir, local_only=True)

        conn = sync_state.open_state_db(paths["state_db"])
        try:
            self.assertEqual(len(sync_state.get_pending_downloads(conn)), 0)
            self.assertEqual(len(sync_state.get_pending_extractions(conn)), 0)
            pending_conv = [r["item_id"] for r in sync_state.get_pending_conversions(conn)]
            self.assertEqual(pending_conv, ["jb-B"])
            removed = [r["item_id"] for r in sync_state.get_removed_items(conn)]
            self.assertEqual(removed, ["jb-ORPHAN"])
        finally:
            conn.close()

    def test_end_to_end_incremental_add_update_and_remove(self):
        paths = sync_state.get_paths(self.data_dir, self.md_dir)
        fake_os = FakeOpenSearchClient()

        zip_store = {
            "https://www.rechtsprechung-im-internet.de/jportal/docs/bsjrs/jb-D1.zip": make_zip_bytes(
                {"jb-D1.xml": make_decision_xml("D1", title="Version 1")}
            ),
            "https://www.rechtsprechung-im-internet.de/jportal/docs/bsjrs/jb-D2.zip": make_zip_bytes(
                {"jb-D2.xml": make_decision_xml("D2", title="Doc 2")}
            ),
        }

        class FakeResp:
            def __init__(self, status_code, data=b"", headers=None):
                self.status_code = status_code
                self._data = data
                self.headers = headers or {}

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def iter_content(self, chunk_size=8192):
                yield self._data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_session_get(_self, url, **_kwargs):
            if url in zip_store:
                return FakeResp(200, zip_store[url])
            return FakeResp(404)

        # --- Run 1: initial sync of D1 + D2 ---
        with open(paths["toc_path"], "w", encoding="utf-8") as f:
            f.write(
                make_toc_xml(
                    [("jb-D1", "2026-01-01T00:00:00Z"), ("jb-D2", "2026-01-01T00:00:00Z")]
                )
            )

        extract_links.sync_toc(data_dir=self.data_dir, markdown_dir=self.md_dir, local_only=True)
        with mock.patch("requests.Session.get", new=fake_session_get):
            dl_stats = download_files.run_downloads(
                data_dir=self.data_dir, markdown_dir=self.md_dir, max_workers=2, delay=0.0
            )
        self.assertEqual(dl_stats, {"attempted": 2, "succeeded": 2, "failed": 0})

        ex_stats = extract_zips.run_extractions(data_dir=self.data_dir, markdown_dir=self.md_dir)
        self.assertEqual(ex_stats, {"attempted": 2, "succeeded": 2, "failed": 0})

        conv_stats = convert_all_to_md.run_conversions(
            data_dir=self.data_dir, markdown_dir=self.md_dir, max_workers=1
        )
        self.assertEqual(conv_stats, {"attempted": 2, "succeeded": 2, "failed": 0})

        with mock.patch.object(ingest.helpers, "streaming_bulk", side_effect=FakeStreamingBulk()):
            ing_stats = ingest.run_ingestion(
                client=fake_os, data_dir=self.data_dir, markdown_dir=self.md_dir
            )
        self.assertEqual(ing_stats["indexed"], 2)
        self.assertEqual(fake_os.count("court-decisions")["count"], 2)
        self.assertEqual(
            fake_os.docs[("court-decisions-v2", "D1")]["title"], "Version 1"
        )

        # --- Run 2: no changes -> 0 work across all stages ---
        extract_links.sync_toc(data_dir=self.data_dir, markdown_dir=self.md_dir, local_only=True)
        conn = sync_state.open_state_db(paths["state_db"])
        try:
            self.assertFalse(sync_state.has_pending_work(conn))
        finally:
            conn.close()

        # --- Run 3: D1 updated, D2 removed, D3 added ---
        zip_store["https://www.rechtsprechung-im-internet.de/jportal/docs/bsjrs/jb-D1.zip"] = make_zip_bytes(
            {"jb-D1.xml": make_decision_xml("D1", title="Version 2")}
        )
        zip_store["https://www.rechtsprechung-im-internet.de/jportal/docs/bsjrs/jb-D3.zip"] = make_zip_bytes(
            {"jb-D3.xml": make_decision_xml("D3", title="Doc 3")}
        )
        with open(paths["toc_path"], "w", encoding="utf-8") as f:
            f.write(
                make_toc_xml(
                    [("jb-D1", "2026-02-01T00:00:00Z"), ("jb-D3", "2026-02-01T00:00:00Z")]
                )
            )

        toc_stats = extract_links.sync_toc(
            data_dir=self.data_dir, markdown_dir=self.md_dir, local_only=True
        )
        self.assertEqual(toc_stats["added"], 1)
        self.assertEqual(toc_stats["updated"], 1)
        self.assertEqual(toc_stats["removed"], 1)

        with mock.patch("requests.Session.get", new=fake_session_get):
            dl_stats = download_files.run_downloads(
                data_dir=self.data_dir, markdown_dir=self.md_dir, max_workers=2, delay=0.0
            )
        self.assertEqual(dl_stats["succeeded"], 2)

        extract_zips.run_extractions(data_dir=self.data_dir, markdown_dir=self.md_dir)
        convert_all_to_md.run_conversions(
            data_dir=self.data_dir, markdown_dir=self.md_dir, max_workers=1
        )
        with mock.patch.object(ingest.helpers, "streaming_bulk", side_effect=FakeStreamingBulk()):
            ing_stats = ingest.run_ingestion(
                client=fake_os, data_dir=self.data_dir, markdown_dir=self.md_dir
            )
        self.assertEqual(ing_stats["indexed"], 2)
        self.assertEqual(ing_stats["deleted"], 1)
        self.assertEqual(fake_os.docs[("court-decisions-v2", "D1")]["title"], "Version 2")
        self.assertIn(("court-decisions-v2", "D3"), fake_os.docs)
        self.assertNotIn(("court-decisions-v2", "D2"), fake_os.docs)
        # Local files for removed D2 cleaned up
        self.assertFalse(os.path.exists(os.path.join(paths["download_dir"], "jb-D2.zip")))
        self.assertFalse(os.path.exists(os.path.join(self.md_dir, "jb-D2")))

        # --- Run 4: Zero-downtime mapping upgrade v2 -> v3 via alias swap ---
        with mock.patch.object(ingest.helpers, "streaming_bulk", side_effect=FakeStreamingBulk()):
            ing_stats = ingest.run_ingestion(
                client=fake_os,
                data_dir=self.data_dir,
                markdown_dir=self.md_dir,
                mapping_version=3,
            )
        self.assertEqual(ing_stats["indexed"], 2)
        self.assertEqual(fake_os.indices.aliases["court-decisions"], {"court-decisions-v3"})
        self.assertNotIn("court-decisions-v2", fake_os.indices.indices)
        self.assertEqual(fake_os.count("court-decisions")["count"], 2)

    def test_zip_slip_blocked_and_corrupt_zip_requeued(self):
        paths = sync_state.get_paths(self.data_dir, self.md_dir)
        os.makedirs(paths["download_dir"], exist_ok=True)

        bad_zip_path = os.path.join(paths["download_dir"], "jb-EVIL.zip")
        with open(bad_zip_path, "wb") as f:
            f.write(make_zip_bytes({"../../evil.xml": "<dokument/>"}))

        with open(paths["toc_path"], "w", encoding="utf-8") as f:
            f.write(make_toc_xml([("jb-EVIL", "2026-01-01T00:00:00Z")]))
        extract_links.sync_toc(data_dir=self.data_dir, markdown_dir=self.md_dir, local_only=True)

        stats = extract_zips.run_extractions(data_dir=self.data_dir, markdown_dir=self.md_dir)
        self.assertEqual(stats["failed"], 1)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "evil.xml")))

    def test_conditional_get_304_preserves_toc(self):
        paths = sync_state.get_paths(self.data_dir, self.md_dir)
        toc_xml = make_toc_xml([("jb-D1", "2026-01-01T00:00:00Z")])
        with open(paths["toc_path"], "w", encoding="utf-8") as f:
            f.write(toc_xml)

        # Seed DB with an ETag
        extract_links.sync_toc(data_dir=self.data_dir, markdown_dir=self.md_dir, local_only=True)
        conn = sync_state.open_state_db(paths["state_db"])
        with conn:
            sync_state.set_meta(conn, "toc_etag", '"abc123"')
        conn.close()

        class Fake304:
            status_code = 304
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        captured_headers = {}

        def fake_get(_url, headers=None, **_kwargs):
            captured_headers.update(headers or {})
            return Fake304()

        with mock.patch("extract_links.requests.get", side_effect=fake_get):
            stats = extract_links.sync_toc(data_dir=self.data_dir, markdown_dir=self.md_dir)

        self.assertEqual(captured_headers.get("If-None-Match"), '"abc123"')
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["added"], 0)
        self.assertTrue(os.path.exists(paths["toc_path"]))

    def test_pipeline_lock_prevents_overlap(self):
        lock_path = os.path.join(self.data_dir, ".pipeline.lock")
        with scheduler.pipeline_lock(lock_path) as first:
            self.assertTrue(first)
            with scheduler.pipeline_lock(lock_path) as second:
                self.assertFalse(second)

    def test_concrete_index_migrates_to_alias_and_reconciles_orphans(self):
        paths = sync_state.get_paths(self.data_dir, self.md_dir)
        fake_os = FakeOpenSearchClient()
        # Legacy concrete index at mapping v2 with D1 + an orphan doc
        fake_os.indices.indices["court-decisions"] = 2
        fake_os.docs[("court-decisions", "D1")] = {"doknr": "D1", "title": "Old"}
        fake_os.docs[("court-decisions", "ORPHAN99")] = {"doknr": "ORPHAN99", "title": "Stale"}

        # D1 already converted on disk
        md_folder = os.path.join(self.md_dir, "jb-D1")
        os.makedirs(md_folder, exist_ok=True)
        with open(os.path.join(md_folder, "jb-D1.md"), "w", encoding="utf-8") as f:
            f.write("# D1")
        with open(os.path.join(md_folder, "jb-D1.json"), "w", encoding="utf-8") as f:
            json.dump({"doknr": "D1", "title": "Old", "datum": "20250110"}, f)

        with open(paths["toc_path"], "w", encoding="utf-8") as f:
            f.write(make_toc_xml([("jb-D1", "2026-01-01T00:00:00Z")]))
        extract_links.sync_toc(data_dir=self.data_dir, markdown_dir=self.md_dir, local_only=True)

        # Same mapping version: D1 is reconciled (0 indexed!), ORPHAN99 is deleted!
        with mock.patch.object(ingest.helpers, "streaming_bulk", side_effect=FakeStreamingBulk()):
            stats = ingest.run_ingestion(
                client=fake_os, data_dir=self.data_dir, markdown_dir=self.md_dir, mapping_version=2
            )
        self.assertEqual(stats["indexed"], 0)
        self.assertEqual(stats["deleted"], 1)
        self.assertNotIn(("court-decisions", "ORPHAN99"), fake_os.docs)

        # Bumping mapping version migrates concrete index -> alias
        with mock.patch.object(ingest.helpers, "streaming_bulk", side_effect=FakeStreamingBulk()):
            stats = ingest.run_ingestion(
                client=fake_os, data_dir=self.data_dir, markdown_dir=self.md_dir, mapping_version=3
            )
        self.assertEqual(stats["indexed"], 1)
        self.assertNotIn("court-decisions", fake_os.indices.indices)
        self.assertEqual(fake_os.indices.aliases["court-decisions"], {"court-decisions-v3"})

    def test_partial_bulk_failure_keeps_only_failed_doc_pending(self):
        paths = sync_state.get_paths(self.data_dir, self.md_dir)
        fake_os = FakeOpenSearchClient()
        fake_os.fail_ids.add("D2")

        for item_id, doknr in (("jb-D1", "D1"), ("jb-D2", "D2")):
            folder = os.path.join(self.md_dir, item_id)
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, f"{item_id}.md"), "w", encoding="utf-8") as f:
                f.write(f"# {doknr}")
            with open(os.path.join(folder, f"{item_id}.json"), "w", encoding="utf-8") as f:
                json.dump({"doknr": doknr, "title": doknr, "datum": "20250110"}, f)

        with open(paths["toc_path"], "w", encoding="utf-8") as f:
            f.write(
                make_toc_xml(
                    [("jb-D1", "2026-01-01T00:00:00Z"), ("jb-D2", "2026-01-01T00:00:00Z")]
                )
            )
        extract_links.sync_toc(data_dir=self.data_dir, markdown_dir=self.md_dir, local_only=True)

        with mock.patch.object(ingest.helpers, "streaming_bulk", side_effect=FakeStreamingBulk()):
            stats = ingest.run_ingestion(
                client=fake_os, data_dir=self.data_dir, markdown_dir=self.md_dir
            )
        self.assertEqual(stats["indexed"], 1)
        self.assertEqual(stats["failed"], 1)

        conn = sync_state.open_state_db(paths["state_db"])
        try:
            still_pending = [r["item_id"] for r in sync_state.get_pending_ingestions(conn)]
            self.assertEqual(still_pending, ["jb-D2"])
        finally:
            conn.close()

        # Once transient error clears, retry indexes only D2
        fake_os.fail_ids.clear()
        with mock.patch.object(ingest.helpers, "streaming_bulk", side_effect=FakeStreamingBulk()):
            stats2 = ingest.run_ingestion(
                client=fake_os, data_dir=self.data_dir, markdown_dir=self.md_dir
            )
        self.assertEqual(stats2["indexed"], 1)
        self.assertEqual(stats2["failed"], 0)

    def test_scheduler_retries_and_recovers(self):
        attempts = {"n": 0}

        def flaky_once(_paths):
            attempts["n"] += 1
            return attempts["n"] >= 2

        scheduler._stop_event.clear()
        with (
            mock.patch.object(scheduler, "get_paths", return_value=sync_state.get_paths(self.data_dir, self.md_dir)),
            mock.patch.object(scheduler, "_execute_pipeline_once", side_effect=flaky_once),
        ):
            ok = scheduler.run_pipeline(retry_delays=(0, 0))
        self.assertTrue(ok)
        self.assertEqual(attempts["n"], 2)


if __name__ == "__main__":
    unittest.main()
