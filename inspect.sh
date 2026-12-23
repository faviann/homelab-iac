#!/bin/bash
# Read-only managed-host diagnostics.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$PROJECT_ROOT/scripts/lib/uv-prerequisite.sh"

usage() {
    cat <<'EOF'
Usage: ./inspect.sh <operation> [options]

Operations:
  credentials                 Validate Proxmox API credentials and permissions
  connectivity [--limit <targets>]
                              Check managed-LXC SSH connectivity
  containers                  List every LXC on the Proxmox node
  plan [--limit <targets>]    Report lifecycle planning problems without execution
  vars <host> | vars --graph  Show merged variables masked, or the inventory graph
  probe <https-url>...        GET routed service URLs as a user would, without
                              following redirects; fails on no response or 4xx/5xx
  journey <https-url>...      Sign in to Authentik as verify-agent, then GET each URL
                              in that session, following redirects; fails unless
                              each ends on a 2xx outside the sign-in flow

Options:
  --limit <targets>           Select hosts with Ansible limit grammar
  --help                      Show this help
EOF
}

usage_error() {
    echo "inspect.sh: $1" >&2
    echo "Try './inspect.sh --help' for usage." >&2
    exit 2
}

requires_check_mode=false
takes_urls=false
operation="${1:-}"
case "$operation" in
    --help)
        usage
        exit 0
        ;;
    credentials)
        playbook="playbooks/validate-credentials.yml"
        supports_limit=false
        shift
        ;;
    connectivity)
        playbook="playbooks/lab-connectivity.yml"
        supports_limit=true
        shift
        ;;
    containers)
        playbook="playbooks/proxmox_api_check.yml"
        supports_limit=false
        shift
        ;;
    plan)
        playbook="playbooks/validate-infrastructure.yml"
        supports_limit=true
        requires_check_mode=true
        shift
        ;;
    probe)
        playbook="playbooks/service-probe.yml"
        supports_limit=false
        takes_urls=true
        shift
        ;;
    journey)
        playbook="playbooks/service-journey.yml"
        supports_limit=false
        takes_urls=true
        shift
        ;;
    vars)
        shift
        (($# == 1)) || usage_error "vars requires one host or --graph"
        [[ "$1" == "--graph" || "$1" != -* ]] || usage_error "unknown option"
        require_uv || exit 1
        if [[ "$1" == "--graph" ]]; then
            unset ANSIBLE_VAULT_PASSWORD_FILE ANSIBLE_VAULT_IDENTITY_LIST
            if uv run --locked ansible-inventory \
                -i inventory/hosts.yml --graph 2>/dev/null; then
                exit 0
            fi
            exit 1
        fi
        if [[ -z "${ANSIBLE_VAULT_PASSWORD_FILE:-}" && -f "$HOME/.ansible/vault-pass" ]]; then
            export ANSIBLE_VAULT_PASSWORD_FILE="$HOME/.ansible/vault-pass"
        fi
        if ! masked_inventory_file="$(mktemp)"; then
            exit 1
        fi
        trap 'rm -f -- "$masked_inventory_file"' EXIT
        if uv run --locked ansible-inventory \
            -i inventory/hosts.yml -e @inventory/vault.yml --host "$1" --yaml 2>/dev/null \
            | uv run --locked python -m scripts.masked_inventory \
                >"$masked_inventory_file" 2>/dev/null; then
            if cat "$masked_inventory_file"; then
                exit 0
            fi
        fi
        exit 1
        ;;
    "")
        usage_error "an operation is required"
        ;;
    *)
        usage_error "unknown operation"
        ;;
esac

limit_pattern=""
probe_urls=""
while (($#)); do
    case "$1" in
        --limit)
            $supports_limit || usage_error "--limit is not valid for this operation"
            (($# >= 2)) && [[ -n "$2" ]] && [[ "$2" != -* ]] || \
                usage_error "$1 requires a value"
            limit_pattern="$2"
            shift 2
            ;;
        --help)
            usage
            exit 0
            ;;
        https://*)
            $takes_urls || usage_error "unknown option"
            [[ "$1" != *[,[:space:]\'\"\\{]* ]] || \
                usage_error "a URL cannot contain commas, whitespace, quotes, backslashes, or braces"
            probe_urls+="${probe_urls:+,}$1"
            shift
            ;;
        *)
            $takes_urls && [[ "$1" != -* ]] && usage_error "$operation takes only https:// URLs"
            usage_error "unknown option"
            ;;
    esac
done

arguments=()
if [[ -n "$limit_pattern" ]]; then
    arguments+=("--limit" "$limit_pattern")
    prerequisite_target_pattern="$limit_pattern"
else
    prerequisite_target_pattern="localhost"
fi
$requires_check_mode && arguments+=("--check")
if $takes_urls; then
    [[ -n "$probe_urls" ]] || usage_error "$operation requires at least one https:// URL"
    arguments+=("-e" "probe_urls=$probe_urls")
fi
arguments+=("-e" "prerequisite_target_pattern=$prerequisite_target_pattern")

cd "$PROJECT_ROOT"
exec python3 -m scripts.live_execution inspect.sh shared "$playbook" "${arguments[@]}"
