#!/bin/bash
# scripts/vault_command.py holds the grammar, scripts/vault_operations.py the operations.
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$PROJECT_ROOT/scripts/vault_command.py" "$@"
