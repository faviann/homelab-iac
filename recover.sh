#!/bin/bash
# Locked entry point for enrollment.
cd "$(dirname "${BASH_SOURCE[0]}")" && exec python3 -m scripts.live_command recover.sh "$@"
