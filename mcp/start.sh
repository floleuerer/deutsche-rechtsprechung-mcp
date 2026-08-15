#!/bin/bash
# Wait for OpenSearch to be fully ready is handled in ingest.py, 
# but we can also add a simple sleep or netcat check here if needed.
# ingest.py has a retry loop.

# echo "Running Ingestion..."
# python src/ingest.py

# cryptography 47+ dispatches on the SVE2/SME bits it reads from HWCAP. Docker
# Desktop's arm64 VM advertises them but cannot execute that state, so the
# import dies with SIGILL. Probe it once and fall back to scalar crypto only
# where that is the case; real Linux hosts keep hardware acceleration.
if ! python -c 'import cryptography.hazmat.bindings._rust' 2>/dev/null; then
    echo "ARM crypto dispatch unusable on this host, disabling it."
    export OPENSSL_armcap=0
fi

echo "Starting MCP Server..."
exec python src/server.py
