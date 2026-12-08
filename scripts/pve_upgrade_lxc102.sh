#!/usr/bin/env bash
set -euo pipefail

echo "Optional RAM upgrade for LXC 102 (pve-agent) on Proxmox host pve:"
echo "  - Current host free headroom: ~19-23 GiB"
echo "  - Target for pve-agent (102): 12 GiB RAM + 2 GiB swap"
echo ""
ssh -t pve-host "sudo pct set 102 -memory 12288 -swap 2048 && sudo pct config 102 | grep -E 'memory|swap'"
