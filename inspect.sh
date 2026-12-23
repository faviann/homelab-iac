#!/bin/bash
# Read-only managed-host diagnostics.
cd "$(dirname "${BASH_SOURCE[0]}")" && exec python3 -m scripts.live_command inspect.sh "$@"
