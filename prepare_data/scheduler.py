import argparse
import contextlib
import fcntl
import glob
import logging
import os
import signal
import subprocess
import sys
import threading
import time

import schedule
from ingest import INDEX_NAME, MAPPING_VERSION, get_opensearch_client, wait_for_opensearch
from sync_state import get_paths, has_pending_work, open_state_db, record_run_summary

MARKDOWN_DIR = os.environ.get("MARKDOWN_DIR", "../mcp/markdown")
SCHEDULE_TIME = os.environ.get("SCHEDULE_TIME", "03:00")
DEFAULT_RETRY_DELAYS = (300, 900, 1800)  # 5m, 15m, 30m

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    # Importing ingest already configured the root logger; override it so the
    # scheduler's own format wins.
    force=True,
)
logger = logging.getLogger("DataPipelineScheduler")

_stop_event = threading.Event()


def env_flag(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def get_retry_delays():
    raw = os.environ.get("PIPELINE_RETRY_DELAYS")
    if raw is None:
        return DEFAULT_RETRY_DELAYS
    if not raw.strip():
        return ()
    delays = []
    for part in raw.split(","):
        part = part.strip()
        if part:
            delays.append(max(0, int(part)))
    return tuple(delays)


@contextlib.contextmanager
def pipeline_lock(lock_path):
    """Acquire a non-blocking exclusive file lock so overlapping runs never collide."""
    parent = os.path.dirname(os.path.abspath(lock_path))
    os.makedirs(parent, exist_ok=True)
    lock_file = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        yield False
        return

    try:
        lock_file.write(f"{os.getpid()}\n")
        lock_file.flush()
        yield True
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()


def has_markdown_files():
    """True as soon as a single converted decision is found on the shared volume."""
    matches = glob.iglob(os.path.join(MARKDOWN_DIR, "**", "*.md"), recursive=True)
    return next(matches, None) is not None


def count_indexed_documents(client):
    if not (client.indices.exists_alias(name=INDEX_NAME) or client.indices.exists(index=INDEX_NAME)):
        return 0
    return client.count(index=INDEX_NAME)["count"]


def index_needs_rebuild(client):
    """Return True if the index/alias is missing, empty, or on an older mapping version."""
    try:
        if client.indices.exists_alias(name=INDEX_NAME):
            backing = list(client.indices.get_alias(name=INDEX_NAME).keys())[0]
        elif client.indices.exists(index=INDEX_NAME):
            backing = INDEX_NAME
        else:
            return True

        mapping = client.indices.get_mapping(index=backing)
        version = mapping[backing]["mappings"].get("_meta", {}).get("mapping_version", 1)
        if version != MAPPING_VERSION:
            return True
        return client.count(index=INDEX_NAME)["count"] == 0
    except Exception:
        return True


def has_data():
    """Check whether both halves of the pipeline output are already populated.

    The markdown volume and the OpenSearch index have independent lifetimes -
    either one can be wiped on its own (fresh volume, deleted index). The
    pipeline is only skippable when both hold data, so an empty one triggers a
    bootstrap run regardless of RUN_ON_STARTUP.
    """
    if not has_markdown_files():
        logger.info("No markdown files found in %s.", MARKDOWN_DIR)
        return False

    client = get_opensearch_client()
    wait_for_opensearch(client)
    try:
        doc_count = count_indexed_documents(client)
    except Exception as e:
        logger.warning("Could not read index '%s': %s", INDEX_NAME, e)
        return False

    if doc_count == 0:
        logger.info("Index '%s' holds no documents.", INDEX_NAME)
        return False

    logger.info("Existing data found: index '%s' holds %d documents.", INDEX_NAME, doc_count)
    return True


def _run_step(step_name, command):
    logger.info("Step: %s", step_name)
    subprocess.run(command, check=True, text=True, capture_output=False)


def _execute_pipeline_once(paths):
    """Run all incremental pipeline stages once. Returns True on success, False on failure."""
    start_time = time.time()
    py = sys.executable

    try:
        _run_step("Syncing Table of Contents", [py, "extract_links.py"])
    except subprocess.CalledProcessError as e:
        logger.error("Pipeline failed at TOC sync (exit code %d).", e.returncode)
        return False
    except Exception as e:
        logger.error("Unexpected error during TOC sync: %s", e)
        return False

    if _stop_event.is_set():
        logger.info("Shutdown requested; stopping pipeline after TOC sync.")
        return False

    # Short-circuit when nothing changed and OpenSearch is healthy and up to date.
    conn = open_state_db(paths["state_db"])
    try:
        pending = has_pending_work(conn)
    finally:
        conn.close()

    if not pending:
        try:
            client = get_opensearch_client()
            if not index_needs_rebuild(client):
                duration = time.time() - start_time
                logger.info(
                    "No pending changes and index is up to date. Finished in %.2fs.",
                    duration,
                )
                conn = open_state_db(paths["state_db"])
                try:
                    record_run_summary(conn, "ok", {"duration_seconds": round(duration, 2), "noop": True})
                finally:
                    conn.close()
                return True
        except Exception as e:
            logger.warning("Could not verify OpenSearch state during short-circuit check: %s", e)

    steps = [
        ("Downloading new/updated files", [py, "download_files.py"]),
        ("Extracting new/updated ZIPs", [py, "extract_zips.py"]),
        ("Converting new/updated XMLs to Markdown", [py, "convert_all_to_md.py"]),
        ("Ingesting changes to OpenSearch", [py, "ingest.py"]),
    ]

    for step_name, command in steps:
        if _stop_event.is_set():
            logger.info("Shutdown requested; aborting before step '%s'.", step_name)
            return False
        try:
            _run_step(step_name, command)
        except subprocess.CalledProcessError as e:
            logger.error("Pipeline failed at step '%s'. Exit code: %d", step_name, e.returncode)
            conn = open_state_db(paths["state_db"])
            try:
                record_run_summary(conn, f"failed:{step_name}")
            finally:
                conn.close()
            return False
        except Exception as e:
            logger.error("Unexpected error at step '%s': %s", step_name, e)
            conn = open_state_db(paths["state_db"])
            try:
                record_run_summary(conn, f"error:{step_name}")
            finally:
                conn.close()
            return False

    duration = time.time() - start_time
    conn = open_state_db(paths["state_db"])
    try:
        record_run_summary(conn, "ok", {"duration_seconds": round(duration, 2), "noop": False})
    finally:
        conn.close()

    logger.info("Pipeline finished successfully in %.2f seconds.", duration)
    return True


def run_pipeline(retry_delays=None):
    """Acquire exclusive lock and run the pipeline, retrying with backoff on transient failure."""
    paths = get_paths()
    if retry_delays is None:
        retry_delays = get_retry_delays()

    with pipeline_lock(paths["lock_path"]) as acquired:
        if not acquired:
            logger.warning(
                "Another pipeline run already holds lock '%s'; skipping overlapping run.",
                paths["lock_path"],
            )
            return False

        logger.info("Starting data preparation pipeline...")
        max_attempts = 1 + len(retry_delays)
        for attempt in range(max_attempts):
            if _stop_event.is_set():
                return False

            if _execute_pipeline_once(paths):
                logger.info("Next run scheduled for %s.", SCHEDULE_TIME)
                return True

            if attempt < len(retry_delays):
                delay = retry_delays[attempt]
                logger.warning(
                    "Pipeline attempt %d/%d failed; retrying in %d seconds...",
                    attempt + 1,
                    max_attempts,
                    delay,
                )
                if _stop_event.wait(delay):
                    logger.info("Shutdown requested while waiting to retry.")
                    return False

        logger.error(
            "Pipeline failed after %d attempt(s). Will retry at next scheduled run (%s).",
            max_attempts,
            SCHEDULE_TIME,
        )
        return False


def _handle_signal(signum, _frame):
    logger.info("Received signal %d; initiating graceful shutdown...", signum)
    _stop_event.set()


def main():
    parser = argparse.ArgumentParser(description="Schedule and run the Rechtsprechung data pipeline.")
    parser.add_argument("--once", action="store_true", help="Run the pipeline once and exit.")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if args.once:
        ok = run_pipeline(retry_delays=())
        sys.exit(0 if ok else 1)

    schedule.every().day.at(SCHEDULE_TIME).do(run_pipeline)
    logger.info("Scheduler started. Pipeline will run daily at %s.", SCHEDULE_TIME)

    # A bootstrap run always wins over RUN_ON_STARTUP: without data the
    # container would otherwise idle until SCHEDULE_TIME while the MCP server
    # serves nothing.
    if not has_data():
        logger.info("No existing data - performing bootstrap run.")
        run_pipeline()
    elif env_flag("RUN_ON_STARTUP"):
        logger.info("RUN_ON_STARTUP is set - performing initial startup run.")
        run_pipeline()
    else:
        logger.info(
            "Data already present and RUN_ON_STARTUP is off - waiting for %s.",
            SCHEDULE_TIME,
        )

    while not _stop_event.is_set():
        schedule.run_pending()
        _stop_event.wait(30)

    logger.info("Scheduler shut down cleanly.")


if __name__ == "__main__":
    main()
