#!/usr/bin/env bash
# vm_install_gpu_idle_reaper.sh — Installs/updates/uninstalls the gpu-idle-reaper service on GPU VMs
set -euo pipefail
source "$(dirname "$(readlink -f "$0")")/../lib/pve_common.sh"

usage() {
  cat <<EOF
Usage:
  $(basename "$0") [options] [--set KEY=value]... <vmid|range>...
  $(basename "$0") [options] --uninstall <vmid|range>...

Uploads guest/gpu_idle_reaper.py and guest/install_gpu_idle_reaper.sh to the VM
and leaves the gpu-idle-reaper service running: it stops the GPU processes of
the LXD containers that keep GPU memory without computing for a long time,
whatever the inference engine. It starts in dry-run mode (only logs what it
would do); MODE=enforce makes it act. Details: docs/gpu.md

Script options:
  --set KEY=value   Setting for /etc/default/gpu-idle-reaper (repeatable):
                    MODE (dry-run|enforce), IDLE_MINUTES (120), UTIL_THRESHOLD (5),
                    MIN_MEM_MIB (1024), INTERVAL (10), EXCLUDE_GPUS, EXCLUDE_CONTAINERS
                    Settings not given keep their current value on the VM.
  --uninstall       Uninstall the service

Common options:
  -c, --cluster N   Target cluster (default: .env / config/clusters.conf)
  -f, --file F      Read VMs from a file (one vmid per line)
  -n, --dry-run     Show what would be done without changing anything
  -y, --yes         Do not ask for confirmation
  -h, --help        This help

Examples:
  $(basename "$0") 106 109
  $(basename "$0") --set EXCLUDE_GPUS=0 --set EXCLUDE_CONTAINERS=teacher-demo 105
  $(basename "$0") --set MODE=enforce 105 106 109
  $(basename "$0") --uninstall 106
EOF
}

SETTINGS=()
UNINSTALL=0

while (($# > 0)); do
  case "$1" in
    --set)
      need_value "$1" "${2:-}"
      [[ "$2" =~ ^(MODE|IDLE_MINUTES|UTIL_THRESHOLD|MIN_MEM_MIB|INTERVAL|EXCLUDE_GPUS|EXCLUDE_CONTAINERS)=[A-Za-z0-9_.,-]*$ ]] ||
        die_usage "Invalid --set '$2'"
      SETTINGS+=("$2"); shift 2 ;;
    --uninstall) UNINSTALL=1; shift ;;
    *) parse_common_opt "$@"; shift "$COMMON_SHIFT" ;;
  esac
done

prepare_run none

TMP=/tmp/gpu_idle_reaper_install

for VMID in "${VMIDS[@]}"; do
  vm_begin "$VMID" || continue
  vm_require_agent "$VMID" || { vm_fail "VM stopped or without agent"; continue; }

  if ((UNINSTALL)); then
    step "Uninstall gpu-idle-reaper" guest_sh "$VMID" \
      "systemctl disable --now gpu-idle-reaper.service 2>/dev/null; rm -f /etc/systemd/system/gpu-idle-reaper.service /usr/local/bin/gpu_idle_reaper.py && systemctl daemon-reload" ||
      { vm_fail "could not uninstall"; continue; }
    vm_ok "uninstalled"
    continue
  fi

  if ! guest_sh_query "$VMID" "command -v nvidia-smi >/dev/null && command -v python3 >/dev/null"; then
    vm_fail "no nvidia-smi or python3 in the VM"
    continue
  fi
  step "Upload scripts" guest_exec "$VMID" mkdir -p "$TMP" || { vm_fail "could not create $TMP"; continue; }
  if ! guest_upload "$VMID" "$INFRA_ROOT/guest/gpu_idle_reaper.py" "$TMP/gpu_idle_reaper.py" 0755 ||
    ! guest_upload "$VMID" "$INFRA_ROOT/guest/install_gpu_idle_reaper.sh" "$TMP/install_gpu_idle_reaper.sh" 0755; then
    vm_fail "could not upload the scripts"
    continue
  fi
  GUEST_TIMEOUT=120 step "Install service ${SETTINGS[*]:-}" \
    guest_exec "$VMID" bash "$TMP/install_gpu_idle_reaper.sh" install "${SETTINGS[@]}" ||
    { vm_fail "installation failed"; continue; }
  guest_exec "$VMID" rm -rf "$TMP" || true
  vm_ok "${SETTINGS[*]:-installed}"
done

summary
