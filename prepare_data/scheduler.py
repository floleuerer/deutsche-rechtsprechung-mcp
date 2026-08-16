import glob
import logging
import os
import subprocess
import sys
import time

import schedule
from ingest import INDEX_NAME, get_opensearch_client, wait_for_opensearch

MARKDOWN_DIR = os.environ.get('MARKDOWN_DIR', '../mcp/markdown')
SCHEDULE_TIME = "03:00"

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ],
    # Importing ingest already configured the root logger; override it so the
    # scheduler's own format wins.
    force=True
)
logger = logging.getLogger("DataPipelineScheduler")

def env_flag(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")

def has_markdown_files():
    """True as soon as a single converted decision is found on the shared volume."""
    matches = glob.iglob(os.path.join(MARKDOWN_DIR, '**', '*.md'), recursive=True)
    return next(matches, None) is not None

def count_indexed_documents(client):
    if not client.indices.exists(index=INDEX_NAME):
        return 0
    return client.count(index=INDEX_NAME)['count']

def has_data():
    """Check whether both halves of the pipeline output are already populated.

    The markdown volume and the OpenSearch index have independent lifetimes -
    either one can be wiped on its own (fresh volume, deleted index). The
    pipeline is only skippable when both hold data, so an empty one triggers a
    bootstrap run regardless of RUN_ON_STARTUP.
    """
    if not has_markdown_files():
        logger.info(f"No markdown files found in {MARKDOWN_DIR}.")
        return False

    client = get_opensearch_client()
    wait_for_opensearch(client)
    try:
        doc_count = count_indexed_documents(client)
    except Exception as e:
        # Treat an unreadable index as empty: a redundant run is cheaper than
        # starting up with no searchable data.
        logger.warning(f"Could not read index '{INDEX_NAME}': {e}")
        return False

    if doc_count == 0:
        logger.info(f"Index '{INDEX_NAME}' holds no documents.")
        return False

    logger.info(f"Existing data found: index '{INDEX_NAME}' holds {doc_count} documents.")
    return True

def run_pipeline():
    logger.info("Starting scheduled data preparation pipeline...")
    start_time = time.time()
    
    steps = [
        ("Extracting links", ["python", "extract_links.py"]),
        ("Downloading files", ["python", "download_files.py"]),
        ("Extracting ZIPs", ["python", "extract_zips.py"]),
        ("Converting to Markdown", ["python", "convert_all_to_md.py"]),
        ("Ingesting to OpenSearch", ["python", "ingest.py"])
    ]

    # Special handling: Remove TOC to force update
    toc_path = "data/rii-toc.xml"
    if os.path.exists(toc_path):
        logger.info(f"Removing {toc_path} to force Table of Contents update.")
        try:
            os.remove(toc_path)
        except OSError as e:
            logger.error(f"Error removing {toc_path}: {e}")

    for step_name, command in steps:
        logger.info(f"Step: {step_name}")
        try:
            # Run command and wait for it to complete. 
            # stdout/stderr are piped to the container logs.
            subprocess.run(
                command, 
                check=True, 
                text=True,
                capture_output=False  # Let output flow to stdout
            )
        except subprocess.CalledProcessError as e:
            logger.error(f"Pipeline failed at step '{step_name}'. Exit code: {e.returncode}")
            return # Stop pipeline on error
        except Exception as e:
            logger.error(f"Unexpected error at step '{step_name}': {e}")
            return

    duration = time.time() - start_time
    logger.info(f"Pipeline finished successfully in {duration:.2f} seconds.")
    logger.info(f"Next run scheduled for tomorrow at {SCHEDULE_TIME}.")

def main():
    # Schedule the job
    schedule.every().day.at(SCHEDULE_TIME).do(run_pipeline)

    logger.info(f"Scheduler started. Pipeline will run daily at {SCHEDULE_TIME}.")

    # A bootstrap run always wins over RUN_ON_STARTUP: without data the
    # container would otherwise idle until 03:00 while the MCP server serves
    # nothing.
    if not has_data():
        logger.info("No existing data - performing bootstrap run.")
        run_pipeline()
    elif env_flag("RUN_ON_STARTUP"):
        logger.info("RUN_ON_STARTUP is set - performing initial startup run.")
        run_pipeline()
    else:
        logger.info(
            f"Data already present and RUN_ON_STARTUP is off - waiting for {SCHEDULE_TIME}."
        )

    while True:
        schedule.run_pending()
        time.sleep(60)

if __name__ == "__main__":
    main()
