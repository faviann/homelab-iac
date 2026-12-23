#!/bin/bash
# Deterministic, non-live repository validation. See scripts/validate.py.
exec /usr/bin/python3 "$(dirname "${BASH_SOURCE[0]}")/scripts/validate.py" "$@"
