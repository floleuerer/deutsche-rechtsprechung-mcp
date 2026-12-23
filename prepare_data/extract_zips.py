import argparse
import logging
import os
import shutil
import sys
import tempfile
import zipfile

from sync_state import (
    get_paths,
    get_pending_extractions,
    mark_errors_batch,
    mark_extracted_batch,
    open_state_db,
    utc_now_iso,
)
from tqdm import tqdm

COMMIT_BATCH_SIZE = 200

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("extract_zips")


def safe_extract_zip(zip_path, target_folder):
    """Extract a ZIP safely (blocking Zip Slip) into a temp dir, then swap atomically."""
    parent = os.path.dirname(os.path.abspath(target_folder))
    os.makedirs(parent, exist_ok=True)

    tmp_dir = tempfile.mkdtemp(prefix=f".tmp_{os.path.basename(target_folder)}_", dir=parent)
    backup_dir = None
    try:
        real_tmp = os.path.realpath(tmp_dir)
        xml_found = False

        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                # Reject absolute paths and path traversal (Zip Slip).
                dest = os.path.realpath(os.path.join(real_tmp, member.filename))
                if dest != real_tmp and not dest.startswith(real_tmp + os.sep):
                    raise ValueError(f"Unsafe ZIP member path: {member.filename!r}")
                if member.filename.lower().endswith(".xml") and not member.is_dir():
                    xml_found = True
            zf.extractall(real_tmp)

        if not xml_found:
            raise zipfile.BadZipFile("ZIP archive contains no XML files")

        # Swap target_folder cleanly: move old folder aside first, then move new one in.
        if os.path.exists(target_folder):
            backup_dir = tempfile.mkdtemp(prefix=f".old_{os.path.basename(target_folder)}_", dir=parent)
            os.rmdir(backup_dir)
            os.replace(target_folder, backup_dir)

        os.replace(tmp_dir, target_folder)
        tmp_dir = None

        if backup_dir and os.path.exists(backup_dir):
            shutil.rmtree(backup_dir, ignore_errors=True)
            backup_dir = None

    except Exception:
        # Restore backup if we already moved target_folder aside.
        if backup_dir and os.path.exists(backup_dir) and not os.path.exists(target_folder):
            try:
                os.replace(backup_dir, target_folder)
            except OSError:
                pass
        if tmp_dir and os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def run_extractions(data_dir=None, markdown_dir=None, force=False):
    """Extract all pending (new or updated) ZIP archives tracked in sync_state.db."""
    paths = get_paths(data_dir=data_dir, markdown_dir=markdown_dir)
    os.makedirs(paths["extract_dir"], exist_ok=True)

    conn = open_state_db(paths["state_db"])
    try:
        pending = get_pending_extractions(conn, force=force)
        if not pending:
            logger.info("No pending extractions.")
            return {"attempted": 0, "succeeded": 0, "failed": 0}

        logger.info("Extracting %d pending ZIP archive(s)...", len(pending))

        succeeded = 0
        failed = 0
        ok_batch = []
        err_batch = []
        redownload_ids = []

        def flush():
            if ok_batch:
                mark_extracted_batch(conn, ok_batch)
                ok_batch.clear()
            if err_batch:
                mark_errors_batch(conn, err_batch)
                err_batch.clear()
            if redownload_ids:
                now = utc_now_iso()
                with conn:
                    conn.executemany(
                        "UPDATE items SET downloaded_modified = NULL, updated_at = ? WHERE item_id = ?",
                        [(now, item_id) for item_id in redownload_ids],
                    )
                redownload_ids.clear()

        for row in tqdm(pending, unit="file", disable=not sys.stderr.isatty()):
            item_id = row["item_id"]
            dl_modified = row["downloaded_modified"]
            zip_path = os.path.join(paths["download_dir"], f"{item_id}.zip")
            target_folder = os.path.join(paths["extract_dir"], item_id)

            if not os.path.isfile(zip_path):
                failed += 1
                redownload_ids.append(item_id)
                err_batch.append(("extract: missing zip file, queued for re-download", item_id))
                continue

            try:
                safe_extract_zip(zip_path, target_folder)
                succeeded += 1
                ok_batch.append((dl_modified, item_id))
            except zipfile.BadZipFile as e:
                failed += 1
                logger.warning("Corrupt ZIP '%s' (%s) - removing so it re-downloads next run.", zip_path, e)
                try:
                    os.unlink(zip_path)
                except OSError:
                    pass
                redownload_ids.append(item_id)
                err_batch.append((f"extract: bad zip ({e})", item_id))
            except Exception as e:
                failed += 1
                logger.warning("Error extracting '%s': %s", zip_path, e)
                err_batch.append((f"extract: {e}", item_id))

            if len(ok_batch) + len(err_batch) >= COMMIT_BATCH_SIZE:
                flush()

        flush()
        stats = {"attempted": len(pending), "succeeded": succeeded, "failed": failed}
        logger.info(
            "Extraction complete: attempted=%d, succeeded=%d, failed=%d",
            stats["attempted"],
            stats["succeeded"],
            stats["failed"],
        )
        return stats
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Extract new or updated court decision ZIPs.")
    parser.add_argument("--force", action="store_true", help="Re-extract all downloaded items.")
    args = parser.parse_args()

    stats = run_extractions(force=args.force)
    attempted = stats["attempted"]
    failed = stats["failed"]
    if attempted > 0 and (failed == attempted or (failed > 5 and failed / attempted > 0.2)):
        logger.error("Too many extraction failures (%d/%d); aborting step.", failed, attempted)
        sys.exit(1)


if __name__ == "__main__":
    main()
