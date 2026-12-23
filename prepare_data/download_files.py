import argparse
import logging
import os
import random
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from requests.adapters import HTTPAdapter
from sync_state import (
    get_paths,
    get_pending_downloads,
    mark_downloaded_batch,
    mark_errors_batch,
    open_state_db,
)
from tqdm import tqdm

DEFAULT_MAX_WORKERS = int(os.environ.get("DOWNLOAD_WORKERS", "5"))
DEFAULT_DELAY = float(os.environ.get("DOWNLOAD_DELAY", "0.3"))
MAX_RETRIES = 3
CONNECT_TIMEOUT = 15
READ_TIMEOUT = 45
COMMIT_BATCH_SIZE = 50

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("download_files")

_thread_local = threading.local()


def _get_session(pool_size):
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": "rechtssprechung-mcp/1.0"})
        adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _thread_local.session = session
    return session


def validate_zip_file(path):
    """Verify the file is a readable ZIP archive containing at least one XML file."""
    with zipfile.ZipFile(path, "r") as zf:
        bad_member = zf.testzip()
        if bad_member is not None:
            raise zipfile.BadZipFile(f"Corrupt member in archive: {bad_member}")
        if not any(name.lower().endswith(".xml") for name in zf.namelist()):
            raise zipfile.BadZipFile("ZIP archive contains no XML files")


def _retry_after_seconds(response, attempt):
    raw = response.headers.get("Retry-After")
    if raw:
        try:
            return max(1.0, min(60.0, float(raw)))
        except ValueError:
            pass
    return (2 ** (attempt + 1)) + random.uniform(0.0, 1.0)


def download_item(item_id, url, toc_modified, download_dir, delay=DEFAULT_DELAY, pool_size=DEFAULT_MAX_WORKERS):
    """Download a single ZIP atomically and validate it before committing."""
    filename = f"{item_id}.zip"
    filepath = os.path.join(download_dir, filename)
    session = _get_session(pool_size)

    if delay > 0:
        time.sleep(random.uniform(delay * 0.5, delay * 1.5))

    last_error = "unknown error"
    for attempt in range(MAX_RETRIES):
        tmp_path = None
        try:
            with session.get(url, stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)) as response:
                if response.status_code in (429, 500, 502, 503, 504):
                    last_error = f"HTTP {response.status_code}"
                    if attempt < MAX_RETRIES - 1:
                        time.sleep(_retry_after_seconds(response, attempt))
                        continue
                    return item_id, toc_modified, False, last_error

                if response.status_code == 404:
                    return item_id, toc_modified, False, "HTTP 404 Not Found"

                response.raise_for_status()

                fd, tmp_path = tempfile.mkstemp(prefix=f".{item_id}-", suffix=".zip.tmp", dir=download_dir)
                with os.fdopen(fd, "wb") as f:
                    for chunk in response.iter_content(chunk_size=16384):
                        if chunk:
                            f.write(chunk)

            validate_zip_file(tmp_path)
            os.replace(tmp_path, filepath)
            tmp_path = None
            return item_id, toc_modified, True, None

        except (requests.RequestException, zipfile.BadZipFile, OSError) as e:
            last_error = str(e)
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            if attempt < MAX_RETRIES - 1:
                time.sleep((2 ** (attempt + 1)) + random.uniform(0.0, 0.5))

    return item_id, toc_modified, False, last_error


def run_downloads(
    data_dir=None,
    markdown_dir=None,
    max_workers=DEFAULT_MAX_WORKERS,
    delay=DEFAULT_DELAY,
    force=False,
):
    """Download all pending (new or updated) ZIP archives tracked in sync_state.db."""
    paths = get_paths(data_dir=data_dir, markdown_dir=markdown_dir)
    os.makedirs(paths["download_dir"], exist_ok=True)

    conn = open_state_db(paths["state_db"])
    try:
        pending = get_pending_downloads(conn, force=force)
        if not pending:
            logger.info("No pending downloads.")
            return {"attempted": 0, "succeeded": 0, "failed": 0}

        logger.info("Downloading %d pending file(s) with %d worker(s)...", len(pending), max_workers)

        succeeded = 0
        failed = 0
        ok_batch = []
        err_batch = []

        def flush():
            if ok_batch:
                mark_downloaded_batch(conn, ok_batch)
                ok_batch.clear()
            if err_batch:
                mark_errors_batch(conn, err_batch)
                err_batch.clear()

        workers = max(1, min(max_workers, len(pending)))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(
                    download_item,
                    row["item_id"],
                    row["url"],
                    row["toc_modified"],
                    paths["download_dir"],
                    delay,
                    workers,
                )
                for row in pending
            ]
            with tqdm(
                total=len(futures),
                unit="file",
                disable=not sys.stderr.isatty(),
            ) as bar:
                for future in as_completed(futures):
                    item_id, toc_modified, ok, err = future.result()
                    if ok:
                        succeeded += 1
                        ok_batch.append((toc_modified, item_id))
                    else:
                        failed += 1
                        err_batch.append((f"download: {err}", item_id))
                        if failed <= 20:
                            logger.warning("Download failed for %s: %s", item_id, err)
                    bar.update(1)
                    if len(ok_batch) + len(err_batch) >= COMMIT_BATCH_SIZE:
                        flush()

        flush()
        stats = {"attempted": len(pending), "succeeded": succeeded, "failed": failed}
        logger.info(
            "Downloads finished: attempted=%d, succeeded=%d, failed=%d",
            stats["attempted"],
            stats["succeeded"],
            stats["failed"],
        )
        return stats
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Download new or updated court decision ZIPs.")
    parser.add_argument("--force", action="store_true", help="Re-download all active items in TOC.")
    parser.add_argument("--workers", type=int, default=DEFAULT_MAX_WORKERS, help="Concurrent download threads.")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="Base delay in seconds between downloads.")
    args = parser.parse_args()

    stats = run_downloads(max_workers=args.workers, delay=args.delay, force=args.force)
    # Fail the step if every download failed or if a large outage occurred (>20% and >5 failures).
    attempted = stats["attempted"]
    failed = stats["failed"]
    if attempted > 0 and (failed == attempted or (failed > 5 and failed / attempted > 0.2)):
        logger.error("Too many download failures (%d/%d); aborting step.", failed, attempted)
        sys.exit(1)


if __name__ == "__main__":
    main()
