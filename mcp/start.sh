#!/bin/bash
set -euo pipefail

# cryptography 47+ dispatches on the SVE2/SME bits it reads from HWCAP. Docker
# Desktop's arm64 VM advertises them but cannot execute that state, so the
# import dies with SIGILL. Probe it once and fall back to scalar crypto only
# where that is the case; real Linux hosts keep hardware acceleration.
if ! python -c 'import cryptography.hazmat.bindings._rust' 2>/dev/null; then
    echo "ARM crypto dispatch unusable on this host, disabling it." >&2
    export OPENSSL_armcap=0
fi

echo "Starting Rechtsprechung MCP Server..." >&2
exec rechtssprechung-mcp "$@"
