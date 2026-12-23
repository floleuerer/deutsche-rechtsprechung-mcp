import argparse
import glob
import json
import logging
import os
import sys
from concurrent.futures import ProcessPoolExecutor

from sync_state import (
    atomic_write_text,
    get_paths,
    get_pending_conversions,
    mark_converted_batch,
    mark_errors_batch,
    open_state_db,
)
from tqdm import tqdm
from xml_to_md import convert_xml_to_md_text

COMMIT_BATCH_SIZE = 200
MIN_ITEMS_FOR_POOL = 16

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("convert_all_to_md")


def get_safe_worker_count():
    env_workers = os.environ.get("MAX_WORKERS")
    if env_workers and env_workers.isdigit():
        return max(1, int(env_workers))

    cpu_count = os.cpu_count() or 1
    return max(1, cpu_count // 2)


def find_xml_for_item(extract_dir, item_id):
    """Locate the XML file for an extracted item directory."""
    item_dir = os.path.join(extract_dir, item_id)
    direct = os.path.join(item_dir, f"{item_id}.xml")
    if os.path.isfile(direct):
        return direct
    matches = glob.glob(os.path.join(item_dir, "**", "*.xml"), recursive=True)
    return matches[0] if matches else None


def process_item(task):
    item_id, extracted_modified, xml_path, md_dir = task
    if not xml_path or not os.path.isfile(xml_path):
        return item_id, extracted_modified, None, f"XML file not found for {item_id}"

    try:
        markdown_content, metadata = convert_xml_to_md_text(xml_path)
        item_out_dir = os.path.join(md_dir, item_id)
        md_path = os.path.join(item_out_dir, f"{item_id}.md")
        json_path = os.path.join(item_out_dir, f"{item_id}.json")

        atomic_write_text(md_path, markdown_content)
        atomic_write_text(json_path, json.dumps(metadata, ensure_ascii=False, indent=2))
        return item_id, extracted_modified, metadata.get("doknr", ""), None
    except Exception as e:
        return item_id, extracted_modified, None, f"Error processing {xml_path}: {e}"


def run_conversions(data_dir=None, markdown_dir=None, max_workers=None, force=False):
    """Convert all pending (new or updated) XML files to Markdown and JSON."""
    paths = get_paths(data_dir=data_dir, markdown_dir=markdown_dir)
    os.makedirs(paths["markdown_dir"], exist_ok=True)
    workers = max_workers if max_workers is not None else get_safe_worker_count()

    conn = open_state_db(paths["state_db"])
    try:
        pending = get_pending_conversions(conn, force=force)
        if not pending:
            logger.info("No pending conversions.")
            return {"attempted": 0, "succeeded": 0, "failed": 0}

        tasks = [
            (
                row["item_id"],
                row["extracted_modified"],
                find_xml_for_item(paths["extract_dir"], row["item_id"]),
                paths["markdown_dir"],
            )
            for row in pending
        ]

        use_pool = workers > 1 and len(tasks) >= MIN_ITEMS_FOR_POOL
        logger.info(
            "Converting %d pending XML file(s) (%s)...",
            len(tasks),
            f"{workers} processes" if use_pool else "in-process",
        )

        succeeded = 0
        failed = 0
        ok_batch = []
        err_batch = []

        def flush():
            if ok_batch:
                mark_converted_batch(conn, ok_batch)
                ok_batch.clear()
            if err_batch:
                mark_errors_batch(conn, err_batch)
                err_batch.clear()

        def handle_result(result):
            nonlocal succeeded, failed
            item_id, extracted_modified, doknr, err = result
            if err is None:
                succeeded += 1
                ok_batch.append((extracted_modified, doknr, item_id))
            else:
                failed += 1
                err_batch.append((f"convert: {err}", item_id))
                if failed <= 20:
                    logger.warning("%s", err)
            if len(ok_batch) + len(err_batch) >= COMMIT_BATCH_SIZE:
                flush()

        if use_pool:
            chunksize = max(1, min(32, len(tasks) // (workers * 4) or 1))
            with ProcessPoolExecutor(max_workers=workers) as executor:
                results = executor.map(process_item, tasks, chunksize=chunksize)
                for res in tqdm(results, total=len(tasks), unit="file", disable=not sys.stderr.isatty()):
                    handle_result(res)
        else:
            for task in tqdm(tasks, total=len(tasks), unit="file", disable=not sys.stderr.isatty()):
                handle_result(process_item(task))

        flush()
        stats = {"attempted": len(tasks), "succeeded": succeeded, "failed": failed}
        logger.info(
            "Conversion complete: attempted=%d, succeeded=%d, failed=%d",
            stats["attempted"],
            stats["succeeded"],
            stats["failed"],
        )
        return stats
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Convert new or updated XML decisions to Markdown and JSON.")
    parser.add_argument("--force", action="store_true", help="Re-convert all extracted items.")
    parser.add_argument("--workers", type=int, default=None, help="Number of worker processes.")
    args = parser.parse_args()

    stats = run_conversions(max_workers=args.workers, force=args.force)
    attempted = stats["attempted"]
    failed = stats["failed"]
    if attempted > 0 and (failed == attempted or (failed > 5 and failed / attempted > 0.2)):
        logger.error("Too many conversion failures (%d/%d); aborting step.", failed, attempted)
        sys.exit(1)


if __name__ == "__main__":
    main()
