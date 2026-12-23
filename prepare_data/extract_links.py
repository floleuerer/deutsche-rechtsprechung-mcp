import argparse
import logging
import os
import sys
import tempfile
import time

import requests
from sync_state import (
    atomic_write_text,
    bootstrap_from_disk_if_empty,
    get_meta,
    get_paths,
    open_state_db,
    parse_toc,
    set_meta,
    sync_toc_items,
)
from tqdm import tqdm

TOC_URL = os.environ.get(
    "TOC_URL", "https://www.rechtsprechung-im-internet.de/rii-toc.xml"
)
REQUEST_TIMEOUT = int(os.environ.get("TOC_TIMEOUT", "60"))
MAX_RETRIES = 3

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("extract_links")


def env_flag(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def download_toc(url, toc_path, etag=None, last_modified=None, force=False, show_progress=True):
    """Download the TOC XML to a temp file using conditional GET.

    Returns (tmp_path, new_etag, new_last_modified, modified_bool).
    When the server responds 304 Not Modified, tmp_path is None and modified_bool is False.
    """
    headers = {"User-Agent": "rechtssprechung-mcp/1.0"}
    if not force and os.path.exists(toc_path):
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

    parent = os.path.dirname(os.path.abspath(toc_path))
    os.makedirs(parent, exist_ok=True)

    last_exc = None
    for attempt in range(MAX_RETRIES):
        tmp_path = None
        try:
            logger.info("Fetching %s (attempt %d/%d)...", url, attempt + 1, MAX_RETRIES)
            with requests.get(
                url,
                headers=headers,
                stream=True,
                timeout=(15, REQUEST_TIMEOUT),
            ) as response:
                if response.status_code == 304:
                    logger.info("TOC not modified on server (HTTP 304).")
                    return None, etag, last_modified, False

                response.raise_for_status()

                total_size = int(response.headers.get("content-length", 0))
                fd, tmp_path = tempfile.mkstemp(prefix=".rii-toc-", suffix=".xml.tmp", dir=parent)
                with os.fdopen(fd, "wb") as f, tqdm(
                    desc=toc_path,
                    total=total_size,
                    unit="iB",
                    unit_scale=True,
                    unit_divisor=1024,
                    disable=not show_progress or not sys.stderr.isatty(),
                ) as bar:
                    for chunk in response.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
                            bar.update(len(chunk))

                new_etag = response.headers.get("ETag")
                new_last_modified = response.headers.get("Last-Modified")
                return tmp_path, new_etag, new_last_modified, True

        except requests.RequestException as e:
            last_exc = e
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            if attempt < MAX_RETRIES - 1:
                sleep_time = 2 ** (attempt + 1)
                logger.warning("Failed fetching TOC (%s), retrying in %ds...", e, sleep_time)
                time.sleep(sleep_time)

    raise RuntimeError(f"Failed to download TOC from {url} after {MAX_RETRIES} attempts: {last_exc}")


def write_links_file(toc_items, links_path):
    """Write data/links.txt atomically for inspection and backwards compatibility."""
    content = "\n".join(url for url, _ in toc_items.values()) + "\n"
    atomic_write_text(links_path, content)


def sync_toc(
    toc_url=TOC_URL,
    data_dir=None,
    markdown_dir=None,
    force=False,
    local_only=False,
    allow_large_deletion=None,
):
    """Fetch rii-toc.xml (unless local_only), validate it, and update sync_state.db."""
    paths = get_paths(data_dir=data_dir, markdown_dir=markdown_dir)
    os.makedirs(paths["data_dir"], exist_ok=True)
    if allow_large_deletion is None:
        allow_large_deletion = env_flag("ALLOW_LARGE_DELETION", False)

    conn = open_state_db(paths["state_db"])
    try:
        # If upgrading an existing deployment that already has rii-toc.xml and
        # downloaded/extracted/markdown files on disk, seed sync_state.db from the
        # existing TOC BEFORE fetching the new one so modified decisions are detected.
        existing_db_count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        if existing_db_count == 0 and os.path.exists(paths["toc_path"]):
            try:
                old_toc_items = parse_toc(paths["toc_path"])
                bootstrap_from_disk_if_empty(
                    conn,
                    old_toc_items,
                    paths["download_dir"],
                    paths["extract_dir"],
                    paths["markdown_dir"],
                )
            except Exception as e:
                logger.warning(
                    "Could not bootstrap from existing %s (%s); will seed from fetched TOC.",
                    paths["toc_path"],
                    e,
                )

        if local_only:
            toc_items = parse_toc(paths["toc_path"])
            if conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0:
                bootstrap_from_disk_if_empty(
                    conn,
                    toc_items,
                    paths["download_dir"],
                    paths["extract_dir"],
                    paths["markdown_dir"],
                )
            stats = sync_toc_items(conn, toc_items, allow_large_deletion=allow_large_deletion)
            write_links_file(toc_items, paths["links_path"])
            logger.info("Synced local TOC: %s", stats)
            return stats

        etag = get_meta(conn, "toc_etag")
        last_modified = get_meta(conn, "toc_last_modified")

        tmp_path, new_etag, new_last_modified, changed = download_toc(
            toc_url,
            paths["toc_path"],
            etag=etag,
            last_modified=last_modified,
            force=force,
        )

        if not changed:
            # Ensure DB is populated even if 304 happened on an empty DB.
            if conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0 and os.path.exists(
                paths["toc_path"]
            ):
                toc_items = parse_toc(paths["toc_path"])
                bootstrap_from_disk_if_empty(
                    conn,
                    toc_items,
                    paths["download_dir"],
                    paths["extract_dir"],
                    paths["markdown_dir"],
                )
                stats = sync_toc_items(conn, toc_items, allow_large_deletion=allow_large_deletion)
                write_links_file(toc_items, paths["links_path"])
                return stats
            total = conn.execute("SELECT COUNT(*) FROM items WHERE in_toc = 1").fetchone()[0]
            stats = {"total": total, "added": 0, "updated": 0, "removed": 0, "unchanged": total}
            logger.info("TOC unchanged (304): %d active items.", total)
            return stats

        try:
            toc_items = parse_toc(tmp_path)
            if conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0:
                bootstrap_from_disk_if_empty(
                    conn,
                    toc_items,
                    paths["download_dir"],
                    paths["extract_dir"],
                    paths["markdown_dir"],
                )
            stats = sync_toc_items(conn, toc_items, allow_large_deletion=allow_large_deletion)
            # Only commit the new TOC file to disk once XML parsing and safety guards pass.
            os.replace(tmp_path, paths["toc_path"])
            tmp_path = None
            with conn:
                set_meta(conn, "toc_etag", new_etag)
                set_meta(conn, "toc_last_modified", new_last_modified)
            write_links_file(toc_items, paths["links_path"])
            logger.info(
                "TOC synced: total=%d, added=%d, updated=%d, removed=%d, unchanged=%d",
                stats["total"],
                stats["added"],
                stats["updated"],
                stats["removed"],
                stats["unchanged"],
            )
            return stats
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Fetch rii-toc.xml and sync item state.")
    parser.add_argument("--force", action="store_true", help="Ignore ETag/Last-Modified and re-download TOC.")
    parser.add_argument("--local-only", action="store_true", help="Parse existing local rii-toc.xml without network.")
    args = parser.parse_args()

    try:
        sync_toc(force=args.force, local_only=args.local_only)
    except Exception as e:
        logger.error("TOC sync failed: %s", e)
        sys.exit(1)


if __name__ == "__main__":
    main()
