import argparse
import glob
import json
import logging
import os
import re
import sys
import time

from opensearchpy import OpenSearch, helpers
from sync_state import (
    cleanup_item_files,
    delete_removed_items,
    doknr_from_item_id,
    get_paths,
    get_pending_ingestions,
    get_removed_items,
    mark_errors_batch,
    mark_indexed_batch,
    open_state_db,
    reset_indexed_state,
)

# Configuration
OPENSEARCH_HOST = os.environ.get("OPENSEARCH_HOST", "opensearch-node1")
OPENSEARCH_PORT = int(os.environ.get("OPENSEARCH_PORT", 9200))
OPENSEARCH_USER = os.environ.get("OPENSEARCH_USER", "admin")
OPENSEARCH_PASSWORD = os.environ.get("OPENSEARCH_PASSWORD", "ComplexPassword123!")
MARKDOWN_DIR = os.environ.get("MARKDOWN_DIR", "../mcp/markdown")
INDEX_NAME = "court-decisions"

# Bump whenever the mapping below changes. On mismatch a new backing index is
# built and swapped behind the 'court-decisions' alias without downtime.
MAPPING_VERSION = 2

BULK_CHUNK_SIZE = int(os.environ.get("INGEST_CHUNK_SIZE", "250"))
BULK_MAX_CHUNK_BYTES = 5 * 1024 * 1024
BULK_REQUEST_TIMEOUT = 60
COMMIT_BATCH_SIZE = 500
LARGE_INGEST_THRESHOLD = 1000

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def get_opensearch_client():
    return OpenSearch(
        hosts=[{"host": OPENSEARCH_HOST, "port": OPENSEARCH_PORT, "scheme": "https"}],
        http_compress=True,
        http_auth=(OPENSEARCH_USER, OPENSEARCH_PASSWORD),
        use_ssl=True,
        verify_certs=False,
        ssl_assert_hostname=False,
        ssl_show_warn=False,
        timeout=BULK_REQUEST_TIMEOUT,
        max_retries=3,
        retry_on_timeout=True,
    )


def wait_for_opensearch(client, max_wait_seconds=None, poll_interval=5):
    logger.info("Waiting for OpenSearch at %s:%s...", OPENSEARCH_HOST, OPENSEARCH_PORT)
    deadline = (time.monotonic() + max_wait_seconds) if max_wait_seconds else None
    while True:
        try:
            if client.ping():
                logger.info("OpenSearch is up!")
                return True
        except Exception as e:
            logger.info("Waiting for OpenSearch... (%s)", e)
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(
                f"OpenSearch at {OPENSEARCH_HOST}:{OPENSEARCH_PORT} did not become ready within {max_wait_seconds}s"
            )
        time.sleep(poll_interval)


def split_aktenzeichen(az):
    """Split a raw 'aktenzeichen' value into its individual case numbers.

    Some decisions carry several, comma separated (e.g.
    '2 BvR 1287/17, 2 BvR 1583/17'). Indexing them as an array keeps every
    single one exactly matchable.
    """
    if not az:
        return []
    parts = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"[,;]", az)]
    seen = set()
    result = []
    for p in parts:
        if p and p not in seen:
            seen.add(p)
            result.append(p)
    return result


def build_index_body(mapping_version=MAPPING_VERSION):
    return {
        "settings": {
            "index": {
                "number_of_shards": 1,
                "number_of_replicas": 0,
            },
            "analysis": {
                "char_filter": {
                    # 'IX ZB 72/08' -> 'IXZB7208': makes spacing/punctuation irrelevant
                    "strip_non_alnum": {
                        "type": "pattern_replace",
                        "pattern": r"[^\p{Alnum}]",
                        "replacement": "",
                    }
                },
                "normalizer": {
                    "az_compact": {
                        "type": "custom",
                        "char_filter": ["strip_non_alnum"],
                        "filter": ["lowercase"],
                    },
                    "lowercase_normalizer": {
                        "type": "custom",
                        "filter": ["lowercase"],
                    },
                },
                "analyzer": {
                    # Tokenizes '26 W (pat) 510/12' into [26, w, pat, 510, 12]
                    "az_analyzer": {
                        "type": "custom",
                        "tokenizer": "standard",
                        "filter": ["lowercase"],
                    }
                },
            },
        },
        "mappings": {
            "_meta": {"mapping_version": mapping_version},
            "properties": {
                "title": {"type": "text", "analyzer": "german"},
                "full_text": {"type": "text", "analyzer": "german"},
                "doknr": {"type": "keyword"},
                "ecli": {
                    "type": "keyword",
                    "fields": {
                        "folded": {"type": "keyword", "normalizer": "lowercase_normalizer"}
                    },
                },
                "az": {
                    "type": "text",
                    "analyzer": "az_analyzer",
                    "fields": {
                        # Exact original spelling
                        "raw": {"type": "keyword", "ignore_above": 256},
                        # Case-, whitespace- and punctuation-insensitive form
                        "compact": {
                            "type": "keyword",
                            "normalizer": "az_compact",
                            "ignore_above": 256,
                        },
                    },
                },
                "datum": {"type": "date", "format": "basic_date"},  # 20100114
                "gericht": {
                    "type": "keyword",
                    "fields": {
                        "folded": {"type": "keyword", "normalizer": "lowercase_normalizer"}
                    },
                },
                "spruchkoerper": {"type": "keyword"},
                "normen": {"type": "text", "analyzer": "german"},
                "leitsatz": {"type": "text", "analyzer": "german"},
                "sonstosatz": {"type": "text", "analyzer": "german"},
                "tenor": {"type": "text", "analyzer": "german"},
                "tatbestand": {"type": "text", "analyzer": "german"},
                "entscheidungsgruende": {"type": "text", "analyzer": "german"},
                "gruende": {"type": "text", "analyzer": "german"},
                "abwmeinung": {"type": "text", "analyzer": "german"},
                "sonstlt": {"type": "text", "analyzer": "german"},
            },
        },
    }


def _next_backing_index_name(client, mapping_version=MAPPING_VERSION):
    base = f"{INDEX_NAME}-v{mapping_version}"
    if not client.indices.exists(index=base):
        return base
    return f"{base}-{int(time.time())}"


def _get_mapping_version(client, concrete_index):
    mapping = client.indices.get_mapping(index=concrete_index)
    return mapping[concrete_index]["mappings"].get("_meta", {}).get("mapping_version", 1)


def prepare_index(client, mapping_version=MAPPING_VERSION):
    """Ensure the index exists and plan zero-downtime rebuilds on mapping upgrades.

    Returns (target_index, needs_full_reindex, swap_plan).
    """
    index_body = build_index_body(mapping_version=mapping_version)

    # Case 1: Logical name is already an alias
    if client.indices.exists_alias(name=INDEX_NAME):
        alias_info = client.indices.get_alias(name=INDEX_NAME)
        backing_indices = list(alias_info.keys())
        current_index = backing_indices[0]
        current_version = _get_mapping_version(client, current_index)
        if current_version == mapping_version:
            logger.info(
                "Alias '%s' -> '%s' already at mapping v%d.",
                INDEX_NAME,
                current_index,
                current_version,
            )
            return current_index, False, None

        new_index = _next_backing_index_name(client, mapping_version=mapping_version)
        logger.warning(
            "Index '%s' (alias '%s') has mapping v%d, expected v%d. "
            "Building '%s' in the background for zero-downtime swap.",
            current_index,
            INDEX_NAME,
            current_version,
            mapping_version,
            new_index,
        )
        client.indices.create(index=new_index, body=index_body)
        return (
            new_index,
            True,
            {"type": "alias_swap", "old_indices": backing_indices, "new_index": new_index},
        )

    # Case 2: Logical name does not exist yet -> create backing index + alias
    if not client.indices.exists(index=INDEX_NAME):
        new_index = _next_backing_index_name(client, mapping_version=mapping_version)
        client.indices.create(index=new_index, body=index_body)
        client.indices.put_alias(index=new_index, name=INDEX_NAME)
        logger.info(
            "Created backing index '%s' (mapping v%d) with alias '%s'.",
            new_index,
            mapping_version,
            INDEX_NAME,
        )
        return new_index, True, None

    # Case 3: Concrete index exists at INDEX_NAME (legacy deployment)
    current_version = _get_mapping_version(client, INDEX_NAME)
    if current_version == mapping_version:
        logger.info("Index '%s' already exists (mapping v%d).", INDEX_NAME, current_version)
        return INDEX_NAME, False, None

    # Build the new backing index FIRST while the old concrete index keeps serving queries.
    new_index = _next_backing_index_name(client, mapping_version=mapping_version)
    logger.warning(
        "Concrete index '%s' has mapping v%d, expected v%d. "
        "Building '%s' before migrating to an alias.",
        INDEX_NAME,
        current_version,
        mapping_version,
        new_index,
    )
    client.indices.create(index=new_index, body=index_body)
    return (
        new_index,
        True,
        {"type": "concrete_to_alias", "old_index": INDEX_NAME, "new_index": new_index},
    )


def finalize_index_swap(client, swap_plan):
    """Atomically cut over the 'court-decisions' alias to the newly built index."""
    if not swap_plan:
        return

    new_index = swap_plan["new_index"]
    client.indices.refresh(index=new_index)

    if swap_plan["type"] == "alias_swap":
        actions = [
            {"remove": {"index": old_idx, "alias": INDEX_NAME}}
            for old_idx in swap_plan["old_indices"]
        ]
        actions.append({"add": {"index": new_index, "alias": INDEX_NAME}})
        client.indices.update_aliases(body={"actions": actions})
        logger.info("Atomically swapped alias '%s' -> '%s'.", INDEX_NAME, new_index)
        for old_idx in swap_plan["old_indices"]:
            try:
                client.indices.delete(index=old_idx)
                logger.info("Deleted superseded index '%s'.", old_idx)
            except Exception as e:
                logger.warning("Could not delete old index '%s': %s", old_idx, e)

    elif swap_plan["type"] == "concrete_to_alias":
        old_index = swap_plan["old_index"]
        client.indices.delete(index=old_index)
        client.indices.put_alias(index=new_index, name=INDEX_NAME)
        logger.info("Migrated concrete index '%s' to alias -> '%s'.", old_index, new_index)


def create_index(client):
    """Backwards-compatible helper returning the active target index name."""
    target_index, _, _ = prepare_index(client)
    return target_index


def build_document(md_path, json_path):
    """Load markdown and JSON metadata from disk and build the OpenSearch document."""
    with open(json_path, "r", encoding="utf-8") as f:
        metadata = json.load(f)

    with open(md_path, "r", encoding="utf-8") as f:
        full_text = f.read()

    doknr = (metadata.get("doknr") or "").strip()
    if not doknr:
        raise ValueError(f"'doknr' metadata is missing in {json_path}")

    doc = {
        "title": metadata.get("title"),
        "full_text": full_text,
        "doknr": doknr,
        "ecli": metadata.get("ecli"),
        "az": split_aktenzeichen(metadata.get("aktenzeichen")),
        "datum": metadata.get("datum"),
        "gericht": f"{metadata.get('gertyp', '')} {metadata.get('gerort', '')}".strip(),
        "spruchkoerper": metadata.get("spruchkoerper"),
        "normen": metadata.get("norm"),
        "leitsatz": metadata.get("leitsatz"),
        "sonstosatz": metadata.get("sonstosatz"),
        "tenor": metadata.get("tenor"),
        "tatbestand": metadata.get("tatbestand"),
        "entscheidungsgruende": metadata.get("entscheidungsgruende"),
        "gruende": metadata.get("gruende"),
        "abwmeinung": metadata.get("abwmeinung"),
        "sonstlt": metadata.get("sonstlt"),
    }

    if metadata.get("doktyp"):
        doc["doktyp"] = metadata["doktyp"]
    if metadata.get("url"):
        doc["url"] = metadata["url"]

    datum = (doc.get("datum") or "").strip()
    if len(datum) == 8 and datum.isdigit():
        doc["datum"] = datum
    else:
        if datum:
            logger.warning("Ignoring non-basic_date datum %r for %s", datum, doknr)
        doc.pop("datum", None)

    return doknr, doc


def fetch_existing_doc_ids(client, target_index):
    """Scroll only document IDs from OpenSearch (no _source) for fast reconciliation."""
    existing_ids = set()
    response = client.search(
        index=target_index,
        scroll="2m",
        body={
            "size": 5000,
            "_source": False,
            "stored_fields": [],
            "query": {"match_all": {}},
        },
    )
    scroll_id = response.get("_scroll_id")
    try:
        hits = response["hits"]["hits"]
        while hits:
            for hit in hits:
                existing_ids.add(hit["_id"])
            if not scroll_id:
                break
            response = client.scroll(scroll_id=scroll_id, scroll="2m")
            scroll_id = response.get("_scroll_id")
            hits = response["hits"]["hits"]
    finally:
        if scroll_id:
            try:
                client.clear_scroll(scroll_id=scroll_id)
            except Exception:
                pass
    return existing_ids


def reconcile_indexed_state(client, conn, target_index):
    """On first run after upgrade, mark docs already in OpenSearch as indexed.

    Only runs when no items in sync_state.db have been marked indexed yet,
    preventing a needless 84k full re-index while still finding missing and
    orphaned documents.
    """
    already_tracked = conn.execute(
        "SELECT COUNT(*) FROM items WHERE indexed_modified IS NOT NULL"
    ).fetchone()[0]
    if already_tracked > 0:
        return 0

    try:
        doc_count = client.count(index=target_index)["count"]
    except Exception:
        return 0

    if doc_count == 0:
        return 0

    logger.info(
        "Reconciling sync state against %d existing documents in '%s'...",
        doc_count,
        target_index,
    )
    indexed_ids = fetch_existing_doc_ids(client, target_index)
    rows = conn.execute(
        "SELECT item_id, doknr, converted_modified FROM items "
        "WHERE in_toc = 1 AND converted_modified IS NOT NULL"
    ).fetchall()

    matched = []
    active_doknrs = set()
    for row in rows:
        doknr = row["doknr"] or doknr_from_item_id(row["item_id"])
        active_doknrs.add(doknr)
        if doknr in indexed_ids:
            matched.append((row["converted_modified"], row["item_id"]))

    if matched:
        mark_indexed_batch(conn, matched)

    # Queue any orphaned documents present in OpenSearch but absent from active TOC items.
    all_active_rows = conn.execute("SELECT item_id, doknr FROM items WHERE in_toc = 1").fetchall()
    for row in all_active_rows:
        active_doknrs.add(row["doknr"] or doknr_from_item_id(row["item_id"]))

    orphans_in_os = indexed_ids - active_doknrs
    if orphans_in_os:
        from sync_state import utc_now_iso

        now = utc_now_iso()
        with conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO items (
                    item_id, url, doknr, toc_modified, in_toc, updated_at
                ) VALUES (?, '', ?, '', 0, ?)
                """,
                [(f"jb-{doknr}", doknr, now) for doknr in sorted(orphans_in_os)],
            )
        logger.info("Found %d orphaned document(s) in OpenSearch queued for removal.", len(orphans_in_os))

    logger.info(
        "Reconciled %d/%d converted items already present in OpenSearch.",
        len(matched),
        len(rows),
    )
    return len(matched)


def _set_refresh_interval(client, target_index, value):
    try:
        client.indices.put_settings(
            index=target_index,
            body={"index": {"refresh_interval": value}},
        )
    except Exception as e:
        logger.warning("Could not update refresh_interval on '%s': %s", target_index, e)


def _bulk_index_items(client, conn, target_index, pending_rows, markdown_dir):
    """Bulk-index pending items with streaming_bulk and batch DB commits."""
    if not pending_rows:
        return 0, 0

    item_lookup = {}
    prep_errors = []

    def generate_actions():
        for row in pending_rows:
            item_id = row["item_id"]
            conv_mod = row["converted_modified"]
            md_path = os.path.join(markdown_dir, item_id, f"{item_id}.md")
            json_path = os.path.join(markdown_dir, item_id, f"{item_id}.json")
            if not (os.path.isfile(md_path) and os.path.isfile(json_path)):
                prep_errors.append((f"ingest: missing md/json for {item_id}", item_id))
                continue
            try:
                doknr, doc = build_document(md_path, json_path)
                item_lookup[doknr] = (item_id, conv_mod)
                yield {"_index": target_index, "_id": doknr, "_source": doc}
            except Exception as e:
                prep_errors.append((f"ingest: {e}", item_id))

    large_load = len(pending_rows) >= LARGE_INGEST_THRESHOLD
    if large_load:
        logger.info(
            "Large bulk ingest (%d docs): disabling refresh_interval during load.",
            len(pending_rows),
        )
        _set_refresh_interval(client, target_index, "-1")

    succeeded = 0
    failed = 0
    ok_batch = []
    err_batch = []

    def flush():
        if ok_batch:
            mark_indexed_batch(conn, ok_batch)
            ok_batch.clear()
        if err_batch:
            mark_errors_batch(conn, err_batch)
            err_batch.clear()

    try:
        for ok, item in helpers.streaming_bulk(
            client,
            generate_actions(),
            chunk_size=BULK_CHUNK_SIZE,
            max_chunk_bytes=BULK_MAX_CHUNK_BYTES,
            raise_on_error=False,
            raise_on_exception=False,
            request_timeout=BULK_REQUEST_TIMEOUT,
            max_retries=3,
        ):
            action_info = item.get("index") or item.get("create") or next(iter(item.values()), {})
            if not isinstance(action_info, dict):
                action_info = {"error": str(item)}
            doc_id = action_info.get("_id")
            mapped = item_lookup.get(doc_id)
            if ok:
                succeeded += 1
                if mapped:
                    item_id, conv_mod = mapped
                    ok_batch.append((conv_mod, item_id))
                if succeeded % 5000 == 0:
                    logger.info("Indexed %d/%d documents...", succeeded, len(pending_rows))
            else:
                failed += 1
                err_detail = action_info.get("error") or str(item)
                if failed <= 20:
                    logger.warning("Failed indexing doc %s: %s", doc_id, err_detail)
                if mapped:
                    item_id, _ = mapped
                    err_batch.append((f"ingest: {err_detail}", item_id))

            if len(ok_batch) + len(err_batch) >= COMMIT_BATCH_SIZE:
                flush()

        if prep_errors:
            failed += len(prep_errors)
            err_batch.extend(prep_errors)
            for err_msg, _ in prep_errors[:10]:
                logger.warning("%s", err_msg)

        flush()
    finally:
        if large_load:
            _set_refresh_interval(client, target_index, "1s")
        try:
            client.indices.refresh(index=target_index)
        except Exception as e:
            logger.warning("Refresh failed on '%s': %s", target_index, e)

    return succeeded, failed


def _bulk_delete_removed(client, conn, target_index, removed_rows, paths):
    """Delete removed decisions from OpenSearch, disk, and sync_state.db."""
    if not removed_rows:
        return 0, 0

    logger.info("Removing %d obsolete decision(s) from index and disk...", len(removed_rows))
    doknr_to_item = {}
    actions = []
    for row in removed_rows:
        item_id = row["item_id"]
        doknr = row["doknr"] or doknr_from_item_id(item_id)
        doknr_to_item[doknr] = item_id
        actions.append({"_op_type": "delete", "_index": target_index, "_id": doknr})

    deleted_item_ids = []
    failed = 0
    for ok, item in helpers.streaming_bulk(
        client,
        actions,
        chunk_size=BULK_CHUNK_SIZE,
        raise_on_error=False,
        raise_on_exception=False,
        request_timeout=BULK_REQUEST_TIMEOUT,
    ):
        info = item.get("delete") or next(iter(item.values()), {})
        if not isinstance(info, dict):
            info = {"error": str(item)}
        doc_id = info.get("_id")
        status = info.get("status")
        # 404 means it was already absent from OpenSearch -> still safe to clean up.
        if ok or status == 404 or info.get("result") == "not_found":
            item_id = doknr_to_item.get(doc_id)
            if item_id:
                cleanup_item_files(
                    item_id,
                    paths["download_dir"],
                    paths["extract_dir"],
                    paths["markdown_dir"],
                )
                deleted_item_ids.append(item_id)
        else:
            failed += 1
            logger.warning("Failed deleting doc %s: %s", doc_id, info)

    if deleted_item_ids:
        delete_removed_items(conn, deleted_item_ids)
        try:
            client.indices.refresh(index=target_index)
        except Exception as e:
            logger.warning("Refresh after delete failed on '%s': %s", target_index, e)

    logger.info("Removed %d obsolete decision(s) (%d failed).", len(deleted_item_ids), failed)
    return len(deleted_item_ids), failed


def _ingest_without_state_db(client, target_index, markdown_dir):
    """Fallback when ingest.py is invoked standalone without sync_state.db."""
    logger.info("No sync_state.db items found; scanning %s directly...", markdown_dir)
    md_files = list(glob.iglob(os.path.join(markdown_dir, "**", "*.md"), recursive=True))
    if not md_files:
        logger.info("No markdown files found in %s.", markdown_dir)
        return 0, 0

    def generate_actions():
        for md_path in md_files:
            json_path = os.path.splitext(md_path)[0] + ".json"
            if not os.path.isfile(json_path):
                continue
            try:
                doknr, doc = build_document(md_path, json_path)
                yield {"_index": target_index, "_id": doknr, "_source": doc}
            except Exception as e:
                logger.warning("Skipping %s: %s", md_path, e)

    large_load = len(md_files) >= LARGE_INGEST_THRESHOLD
    if large_load:
        _set_refresh_interval(client, target_index, "-1")

    succeeded = 0
    failed = 0
    try:
        for ok, item in helpers.streaming_bulk(
            client,
            generate_actions(),
            chunk_size=BULK_CHUNK_SIZE,
            max_chunk_bytes=BULK_MAX_CHUNK_BYTES,
            raise_on_error=False,
            raise_on_exception=False,
            request_timeout=BULK_REQUEST_TIMEOUT,
        ):
            if ok:
                succeeded += 1
                if succeeded % 5000 == 0:
                    logger.info("Indexed %d/%d documents...", succeeded, len(md_files))
            else:
                failed += 1
                if failed <= 20:
                    logger.warning("Bulk index error: %s", item)
    finally:
        if large_load:
            _set_refresh_interval(client, target_index, "1s")
        try:
            client.indices.refresh(index=target_index)
        except Exception:
            pass

    return succeeded, failed


def run_ingestion(
    client=None,
    data_dir=None,
    markdown_dir=None,
    force=False,
    mapping_version=MAPPING_VERSION,
):
    """Incrementally ingest pending decisions, remove obsolete ones, and swap aliases if needed."""
    paths = get_paths(data_dir=data_dir, markdown_dir=markdown_dir)
    if client is None:
        client = get_opensearch_client()
        wait_for_opensearch(client)

    target_index, needs_full_reindex, swap_plan = prepare_index(
        client, mapping_version=mapping_version
    )

    conn = open_state_db(paths["state_db"])
    try:
        db_item_count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        if db_item_count == 0:
            succeeded, failed = _ingest_without_state_db(client, target_index, paths["markdown_dir"])
            if swap_plan and (failed == 0 or succeeded > 0):
                finalize_index_swap(client, swap_plan)
            stats = {"indexed": succeeded, "failed": failed, "deleted": 0, "delete_failed": 0}
            logger.info("Ingestion complete (standalone): %s", stats)
            return stats

        if needs_full_reindex or force:
            reset_indexed_state(conn)
        else:
            reconcile_indexed_state(client, conn, target_index)

        pending = get_pending_ingestions(conn, force=needs_full_reindex or force)
        removed = get_removed_items(conn)

        if not pending and not removed and not swap_plan:
            logger.info("Index '%s' is already up to date.", target_index)
            return {"indexed": 0, "failed": 0, "deleted": 0, "delete_failed": 0}

        if pending:
            logger.info("Ingesting %d pending document(s) into '%s'...", len(pending), target_index)
        succeeded, failed = _bulk_index_items(
            client, conn, target_index, pending, paths["markdown_dir"]
        )

        # Only cut over the alias once the new backing index was populated cleanly.
        if swap_plan:
            if pending and succeeded == 0:
                raise RuntimeError(
                    f"Aborting alias swap to '{target_index}': 0/{len(pending)} documents indexed."
                )
            finalize_index_swap(client, swap_plan)

        deleted, delete_failed = _bulk_delete_removed(client, conn, target_index, removed, paths)

        stats = {
            "indexed": succeeded,
            "failed": failed,
            "deleted": deleted,
            "delete_failed": delete_failed,
        }
        logger.info("Ingestion complete: %s", stats)
        return stats
    finally:
        conn.close()


def ingest_files(client):
    """Backwards-compatible entrypoint."""
    return run_ingestion(client=client)


def main():
    parser = argparse.ArgumentParser(description="Incrementally ingest court decisions into OpenSearch.")
    parser.add_argument("--force", action="store_true", help="Force re-indexing all converted items.")
    args = parser.parse_args()

    logger.info("Starting ingestion process!")
    stats = run_ingestion(force=args.force)
    total_attempted = stats["indexed"] + stats["failed"]
    if total_attempted > 0 and (
        stats["failed"] == total_attempted
        or (stats["failed"] > 5 and stats["failed"] / total_attempted > 0.2)
    ):
        logger.error("Too many ingestion failures (%d/%d); aborting.", stats["failed"], total_attempted)
        sys.exit(1)


if __name__ == "__main__":
    main()
