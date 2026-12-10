#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Bitte mit sudo ausführen: sudo $0 [pve-agent|pve-intern]" >&2
  exit 1
fi

HOST_ROLE="${1:-}"
if [[ -z "$HOST_ROLE" ]]; then
  if [[ -d /home/ubuntu/apotheken-ai ]]; then
    HOST_ROLE="pve-agent"
  elif [[ -d /home/ubuntu/nc-hr-filer ]]; then
    HOST_ROLE="pve-intern"
  else
    echo "Zielverzeichnis nicht gefunden; Hostrolle als Argument angeben (pve-agent oder pve-intern)." >&2
    exit 1
  fi
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "$HOST_ROLE" in
  pve-agent)
    su -s /bin/bash ubuntu -c '(crontab -l 2>/dev/null | grep -v "service_ctl.sh") | crontab -' || true
    if [[ -x /home/ubuntu/apotheken-ai/scripts/service_ctl.sh ]]; then
      su -s /bin/bash ubuntu -c "/home/ubuntu/apotheken-ai/scripts/service_ctl.sh stop" || true
    fi
    if ! systemctl is-active --quiet apotheken-orchestrator.service; then
      pkill -u ubuntu -f "uvicorn apotheken_ai\.server:app" || true
    fi
    if ! systemctl is-active --quiet apotheken-qdrant.service; then
      pkill -u ubuntu -f "/home/ubuntu/apotheken-ai/bin/qdrant" || true
    fi
    rm -f /home/ubuntu/apotheken-ai/data/orchestrator.pid /home/ubuntu/apotheken-ai/data/qdrant.pid
    sleep 1
    install -m 0644 "$SCRIPT_DIR/systemd/apotheken-qdrant.service" /etc/systemd/system/apotheken-qdrant.service
    install -m 0644 "$SCRIPT_DIR/systemd/apotheken-orchestrator.service" /etc/systemd/system/apotheken-orchestrator.service
    install -m 0644 "$SCRIPT_DIR/systemd/apotheken-git-sync.service" /etc/systemd/system/apotheken-git-sync.service
    install -m 0644 "$SCRIPT_DIR/systemd/apotheken-git-sync.timer" /etc/systemd/system/apotheken-git-sync.timer
    systemctl daemon-reload
    systemctl enable --now apotheken-qdrant.service apotheken-orchestrator.service apotheken-git-sync.timer
    systemctl status --no-pager apotheken-qdrant.service apotheken-orchestrator.service apotheken-git-sync.timer
    ;;
  pve-intern)
    su -s /bin/bash ubuntu -c '(crontab -l 2>/dev/null | grep -v "nc_hr_approval_filer.py") | crontab -' || true
    install -m 0644 "$SCRIPT_DIR/systemd/nc-hr-approval-filer.service" /etc/systemd/system/nc-hr-approval-filer.service
    install -m 0644 "$SCRIPT_DIR/systemd/nc-hr-approval-filer.timer" /etc/systemd/system/nc-hr-approval-filer.timer
    systemctl daemon-reload
    systemctl enable --now nc-hr-approval-filer.timer
    systemctl status --no-pager nc-hr-approval-filer.timer
    ;;
  *)
    echo "Unbekannte Rolle '$HOST_ROLE'. Erlaubt: pve-agent | pve-intern" >&2
    exit 2
    ;;
esac
