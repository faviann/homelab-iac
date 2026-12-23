#!/bin/bash
# Locked entry point for full and sliced LXC lifecycle runs.
cd "$(dirname "${BASH_SOURCE[0]}")" && exec python3 -m scripts.run_lifecycle "$@"
