import json
import logging
import os
import shutil
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_DATA_DIR = "data"
DEFAULT_MARKDOWN_DIR = "../mcp/markdown"

# Safety threshold: refuse to accept a TOC that drops more than 10% of a
# populated corpus (e.g., upstream served a truncated XML file).
MAX_DELETION_RATIO = 0.10
MIN_CORPUS_FOR_DELETION_GUARD = 1000


def get_paths(data_dir=None, markdown_dir=None):
    """Resolve all pipeline paths from explicit args or environment variables."""
    data = data_dir or os.environ.get("DATA_DIR", DEFAULT_DATA_DIR)
    markdown = markdown_dir or os.environ.get("MARKDOWN_DIR", DEFAULT_MARKDOWN_DIR)
    return {
        "data_dir": data,
        "toc_path": os.path.join(data, "rii-toc.xml"),
        "links_path": os.path.join(data, "links.txt"),
        "download_dir": os.path.join(data, "downloads"),
        "extract_dir": os.path.join(data, "extracted"),
        "markdown_dir": markdown,
        "state_db": os.path.join(data, "sync_state.db"),
        "lock_path": os.path.join(data, ".pipeline.lock"),
    }


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_url(url):
    """Strip whitespace and upgrade Rechtsprechung-im-Internet HTTP URLs to HTTPS."""
    cleaned = url.strip()
    if cleaned.startswith("http://www.rechtsprechung-im-internet.de/"):
        return "https://" + cleaned[len("http://") :]
    return cleaned


def item_id_from_url(url):
    """Extract a safe item identifier (e.g. 'jb-JURE100054597') from a TOC link."""
    parsed = urlparse(url.strip())
    filename = os.path.basename(parsed.path)
    if not filename or filename in (".", ".."):
        raise ValueError(f"Cannot derive filename from URL: {url!r}")
    stem, _ = os.path.splitext(filename)
    if not stem or "/" in stem or "\\" in stem or ".." in stem:
        raise ValueError(f"Unsafe item id derived from URL: {url!r}")
    return stem


def doknr_from_item_id(item_id):
    """Derive DokNr from a TOC item ID ('jb-JURE100054597' -> 'JURE100054597')."""
    if item_id.startswith("jb-"):
        return item_id[3:]
    return item_id


def atomic_write_text(filepath, content, encoding="utf-8"):
    """Write text atomically via a temp file in the same directory."""
    parent = os.path.dirname(os.path.abspath(filepath))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(content)
        os.replace(tmp_path, filepath)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def open_state_db(db_path):
    """Open (and initialize if needed) the SQLite sync state database."""
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS items (
            item_id TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            doknr TEXT,
            toc_modified TEXT NOT NULL,
            downloaded_modified TEXT,
            extracted_modified TEXT,
            converted_modified TEXT,
            indexed_modified TEXT,
            in_toc INTEGER NOT NULL DEFAULT 1,
            last_error TEXT,
            fail_count INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_items_in_toc ON items(in_toc);
        CREATE INDEX IF NOT EXISTS idx_items_doknr ON items(doknr);
        """
    )
    return conn


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else default


def set_meta(conn, key, value):
    if value is None:
        conn.execute("DELETE FROM meta WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def parse_toc(xml_path):
    """Stream-parse rii-toc.xml into {item_id: (normalized_url, modified)}."""
    if not os.path.exists(xml_path):
        raise FileNotFoundError(f"TOC file not found: {xml_path}")

    items = {}
    for _, elem in ET.iterparse(xml_path, events=("end",)):
        if elem.tag == "item":
            link_text = (elem.findtext("link") or "").strip()
            mod_text = (elem.findtext("modified") or "").strip()
            if link_text:
                url = normalize_url(link_text)
                item_id = item_id_from_url(url)
                items[item_id] = (url, mod_text)
            elem.clear()

    if not items:
        raise ValueError(f"TOC file '{xml_path}' contains no valid items.")

    return items


def _scan_dir_names(directory):
    if not os.path.isdir(directory):
        return set()
    return {entry.name for entry in os.scandir(directory)}


def _scan_nonempty_zips(download_dir):
    if not os.path.isdir(download_dir):
        return set()
    result = set()
    for entry in os.scandir(download_dir):
        if not entry.name.lower().endswith(".zip"):
            continue
        try:
            if entry.is_file() and entry.stat().st_size > 0:
                result.add(os.path.splitext(entry.name)[0])
        except OSError:
            continue
    return result


def bootstrap_from_disk_if_empty(conn, toc_items, download_dir, extract_dir, markdown_dir):
    """Seed sync_state.db from existing files on disk on first run after upgrade.

    Avoids re-downloading or re-converting an already populated corpus while
    still detecting missing outputs (e.g., failed conversions) and orphaned
    files from decisions removed from the TOC.
    """
    existing_count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    if existing_count > 0:
        return False

    downloaded_ids = _scan_nonempty_zips(download_dir)
    extracted_ids = _scan_dir_names(extract_dir)
    markdown_ids = _scan_dir_names(markdown_dir)

    if not (downloaded_ids or extracted_ids or markdown_ids):
        return False

    logger.info(
        "Bootstrapping sync state from existing files on disk "
        "(downloads=%d, extracted=%d, markdown=%d)...",
        len(downloaded_ids),
        len(extracted_ids),
        len(markdown_ids),
    )

    now = utc_now_iso()
    rows = []
    for item_id, (url, modified) in toc_items.items():
        dl_mod = modified if item_id in downloaded_ids else None
        ex_mod = modified if item_id in extracted_ids else None
        # Only count markdown as converted if both .md and .json exist inside its folder.
        conv_mod = None
        if item_id in markdown_ids:
            folder = os.path.join(markdown_dir, item_id)
            if os.path.isfile(os.path.join(folder, f"{item_id}.md")) and os.path.isfile(
                os.path.join(folder, f"{item_id}.json")
            ):
                conv_mod = modified
        rows.append(
            (
                item_id,
                url,
                doknr_from_item_id(item_id),
                modified,
                dl_mod,
                ex_mod,
                conv_mod,
                None,  # indexed_modified reconciled by ingest.py against OpenSearch
                1,
                None,
                0,
                now,
            )
        )

    # Also record orphaned items on disk that are no longer in the TOC so they get cleaned up.
    orphans = (downloaded_ids | extracted_ids | markdown_ids) - set(toc_items.keys())
    for item_id in sorted(orphans):
        if item_id.startswith("."):
            continue
        rows.append(
            (
                item_id,
                "",
                doknr_from_item_id(item_id),
                "",
                None,
                None,
                None,
                None,
                0,
                None,
                0,
                now,
            )
        )

    with conn:
        conn.executemany(
            """
            INSERT INTO items (
                item_id, url, doknr, toc_modified,
                downloaded_modified, extracted_modified, converted_modified, indexed_modified,
                in_toc, last_error, fail_count, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        set_meta(conn, "bootstrapped_from_disk", now)

    logger.info(
        "Bootstrapped %d TOC items and %d orphaned on-disk items into sync_state.db.",
        len(toc_items),
        len(orphans),
    )
    return True


def sync_toc_items(conn, toc_items, allow_large_deletion=False):
    """Apply parsed TOC items to the state DB and return change statistics."""
    existing_rows = conn.execute(
        "SELECT item_id, url, toc_modified, in_toc FROM items"
    ).fetchall()
    existing = {row["item_id"]: row for row in existing_rows}
    active_count = sum(1 for row in existing_rows if row["in_toc"] == 1)

    if (
        not allow_large_deletion
        and active_count >= MIN_CORPUS_FOR_DELETION_GUARD
        and len(toc_items) < int(active_count * (1.0 - MAX_DELETION_RATIO))
    ):
        raise ValueError(
            f"Refusing TOC update: item count dropped from {active_count} to {len(toc_items)} "
            f"(>{int(MAX_DELETION_RATIO * 100)}% drop). Set ALLOW_LARGE_DELETION=true to override."
        )

    now = utc_now_iso()
    to_insert = []
    to_update = []
    unchanged = 0
    added = 0
    updated = 0

    for item_id, (url, modified) in toc_items.items():
        prev = existing.get(item_id)
        if prev is None:
            added += 1
            to_insert.append(
                (item_id, url, doknr_from_item_id(item_id), modified, 1, now)
            )
        elif prev["toc_modified"] != modified or prev["in_toc"] == 0 or prev["url"] != url:
            updated += 1
            to_update.append((url, modified, now, item_id))
        else:
            unchanged += 1

    removed_ids = [
        (now, row["item_id"])
        for row in existing_rows
        if row["in_toc"] == 1 and row["item_id"] not in toc_items
    ]

    with conn:
        if to_insert:
            conn.executemany(
                """
                INSERT INTO items (
                    item_id, url, doknr, toc_modified, in_toc, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                to_insert,
            )
        if to_update:
            conn.executemany(
                """
                UPDATE items
                SET url = ?, toc_modified = ?, in_toc = 1,
                    last_error = NULL, fail_count = 0, updated_at = ?
                WHERE item_id = ?
                """,
                to_update,
            )
        if removed_ids:
            conn.executemany(
                "UPDATE items SET in_toc = 0, updated_at = ? WHERE item_id = ?",
                removed_ids,
            )

    stats = {
        "total": len(toc_items),
        "added": added,
        "updated": updated,
        "removed": len(removed_ids),
        "unchanged": unchanged,
    }
    return stats


def get_pending_downloads(conn, force=False):
    if force:
        return conn.execute(
            "SELECT item_id, url, toc_modified FROM items WHERE in_toc = 1"
        ).fetchall()
    return conn.execute(
        """
        SELECT item_id, url, toc_modified
        FROM items
        WHERE in_toc = 1
          AND (downloaded_modified IS NULL OR downloaded_modified != toc_modified)
        """
    ).fetchall()


def get_pending_extractions(conn, force=False):
    if force:
        return conn.execute(
            "SELECT item_id, downloaded_modified FROM items "
            "WHERE in_toc = 1 AND downloaded_modified IS NOT NULL"
        ).fetchall()
    return conn.execute(
        """
        SELECT item_id, downloaded_modified
        FROM items
        WHERE in_toc = 1
          AND downloaded_modified IS NOT NULL
          AND (extracted_modified IS NULL OR extracted_modified != downloaded_modified)
        """
    ).fetchall()


def get_pending_conversions(conn, force=False):
    if force:
        return conn.execute(
            "SELECT item_id, extracted_modified FROM items "
            "WHERE in_toc = 1 AND extracted_modified IS NOT NULL"
        ).fetchall()
    return conn.execute(
        """
        SELECT item_id, extracted_modified
        FROM items
        WHERE in_toc = 1
          AND extracted_modified IS NOT NULL
          AND (converted_modified IS NULL OR converted_modified != extracted_modified)
        """
    ).fetchall()


def get_pending_ingestions(conn, force=False):
    if force:
        return conn.execute(
            "SELECT item_id, doknr, converted_modified FROM items "
            "WHERE in_toc = 1 AND converted_modified IS NOT NULL"
        ).fetchall()
    return conn.execute(
        """
        SELECT item_id, doknr, converted_modified
        FROM items
        WHERE in_toc = 1
          AND converted_modified IS NOT NULL
          AND (indexed_modified IS NULL OR indexed_modified != converted_modified)
        """
    ).fetchall()


def get_removed_items(conn):
    return conn.execute(
        "SELECT item_id, doknr FROM items WHERE in_toc = 0"
    ).fetchall()


def has_pending_work(conn):
    """Return True if any stage has pending items or removals to process."""
    row = conn.execute(
        """
        SELECT EXISTS(
            SELECT 1 FROM items
            WHERE in_toc = 0
               OR downloaded_modified IS NULL OR downloaded_modified != toc_modified
               OR extracted_modified IS NULL OR extracted_modified != downloaded_modified
               OR converted_modified IS NULL OR converted_modified != extracted_modified
               OR indexed_modified IS NULL OR indexed_modified != converted_modified
        )
        """
    ).fetchone()
    return bool(row[0])


def mark_downloaded_batch(conn, updates):
    """updates: list of (modified, item_id)."""
    if not updates:
        return
    now = utc_now_iso()
    with conn:
        conn.executemany(
            """
            UPDATE items
            SET downloaded_modified = ?, last_error = NULL, fail_count = 0, updated_at = ?
            WHERE item_id = ?
            """,
            [(mod, now, item_id) for mod, item_id in updates],
        )


def mark_extracted_batch(conn, updates):
    """updates: list of (modified, item_id)."""
    if not updates:
        return
    now = utc_now_iso()
    with conn:
        conn.executemany(
            """
            UPDATE items
            SET extracted_modified = ?, last_error = NULL, fail_count = 0, updated_at = ?
            WHERE item_id = ?
            """,
            [(mod, now, item_id) for mod, item_id in updates],
        )


def mark_converted_batch(conn, updates):
    """updates: list of (modified, doknr, item_id)."""
    if not updates:
        return
    now = utc_now_iso()
    with conn:
        conn.executemany(
            """
            UPDATE items
            SET converted_modified = ?, doknr = COALESCE(NULLIF(?, ''), doknr),
                last_error = NULL, fail_count = 0, updated_at = ?
            WHERE item_id = ?
            """,
            [(mod, doknr, now, item_id) for mod, doknr, item_id in updates],
        )


def mark_indexed_batch(conn, updates):
    """updates: list of (modified, item_id)."""
    if not updates:
        return
    now = utc_now_iso()
    with conn:
        conn.executemany(
            """
            UPDATE items
            SET indexed_modified = ?, last_error = NULL, fail_count = 0, updated_at = ?
            WHERE item_id = ?
            """,
            [(mod, now, item_id) for mod, item_id in updates],
        )


def mark_errors_batch(conn, errors):
    """errors: list of (error_msg, item_id)."""
    if not errors:
        return
    now = utc_now_iso()
    with conn:
        conn.executemany(
            """
            UPDATE items
            SET last_error = ?, fail_count = fail_count + 1, updated_at = ?
            WHERE item_id = ?
            """,
            [(str(err)[:500], now, item_id) for err, item_id in errors],
        )


def reset_indexed_state(conn):
    """Clear indexed_modified for all items (e.g. after recreating an index)."""
    now = utc_now_iso()
    with conn:
        conn.execute("UPDATE items SET indexed_modified = NULL, updated_at = ?", (now,))


def delete_removed_items(conn, item_ids):
    """Remove items from the DB after they have been purged from disk and OpenSearch."""
    if not item_ids:
        return
    with conn:
        conn.executemany(
            "DELETE FROM items WHERE item_id = ? AND in_toc = 0",
            [(item_id,) for item_id in item_ids],
        )


def cleanup_item_files(item_id, download_dir, extract_dir, markdown_dir):
    """Remove downloaded zip, extracted directory, and markdown directory for an item."""
    zip_path = os.path.join(download_dir, f"{item_id}.zip")
    if os.path.isfile(zip_path):
        try:
            os.unlink(zip_path)
        except OSError as e:
            logger.warning("Failed to remove zip %s: %s", zip_path, e)

    for base_dir in (extract_dir, markdown_dir):
        target = os.path.join(base_dir, item_id)
        if os.path.isdir(target):
            try:
                shutil.rmtree(target)
            except OSError as e:
                logger.warning("Failed to remove directory %s: %s", target, e)


def record_run_summary(conn, status, stats=None):
    now = utc_now_iso()
    with conn:
        set_meta(conn, "last_run_at", now)
        set_meta(conn, "last_run_status", status)
        if status == "ok":
            set_meta(conn, "last_successful_run", now)
        if stats is not None:
            set_meta(conn, "last_run_stats", json.dumps(stats, ensure_ascii=False))
