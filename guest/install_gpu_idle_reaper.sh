#!/usr/bin/env bash
# install_gpu_idle_reaper.sh — Installs/updates/uninstalls the gpu-idle-reaper systemd service. Runs INSIDE the VM.
# From the host: vm/vm_install_gpu_idle_reaper.sh <vmid>...
set -euo pipefail

SERVICE=/etc/systemd/system/gpu-idle-reaper.service
TARGET=/usr/local/bin/gpu_idle_reaper.py
DEFAULTS=/etc/default/gpu-idle-reaper
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  cat <<EOF
Usage:
  sudo $(basename "$0") install [KEY=value...]   # install or update
  sudo $(basename "$0") uninstall

Copies gpu_idle_reaper.py (from the same directory) to $TARGET and creates the
gpu-idle-reaper service. Settings live in $DEFAULTS; the KEY=value pairs given
here replace the ones already there:
  MODE                dry-run (default) or enforce
  IDLE_MINUTES        minutes without computing before acting (default 120)
  UTIL_THRESHOLD      GPU utilization % that counts as computing (default 5)
  MIN_MEM_MIB         ignore processes using less GPU memory (default 1024)
  INTERVAL            seconds between samples (default 10)
  EXCLUDE_GPUS        GPU indexes never touched, e.g. 0,2
  EXCLUDE_CONTAINERS  LXD containers never touched, e.g. teacher,demo

Examples:
  sudo $(basename "$0") install
  sudo $(basename "$0") install MODE=enforce IDLE_MINUTES=180 EXCLUDE_GPUS=0
EOF
}

[[ "$(id -u)" -eq 0 ]] || { echo "Error: run it as root" >&2; exit 1; }

case "${1:-}" in
  install) shift ;;
  uninstall | remove)
    systemctl disable --now gpu-idle-reaper.service 2>/dev/null || true
    rm -f "$SERVICE" "$TARGET"
    systemctl daemon-reload
    echo "[✓] gpu-idle-reaper uninstalled ($DEFAULTS is kept)"
    exit 0 ;;
  *) usage; exit 0 ;;
esac

[[ -f "$SCRIPT_DIR/gpu_idle_reaper.py" ]] || { echo "Error: gpu_idle_reaper.py not found in $SCRIPT_DIR" >&2; exit 1; }
command -v nvidia-smi >/dev/null || { echo "Error: nvidia-smi not available (NVIDIA drivers installed?)" >&2; exit 1; }
command -v python3 >/dev/null || { echo "Error: python3 not available" >&2; exit 1; }

KEYS="MODE IDLE_MINUTES UTIL_THRESHOLD MIN_MEM_MIB INTERVAL EXCLUDE_GPUS EXCLUDE_CONTAINERS"
[[ -f "$DEFAULTS" ]] || printf '%s\n' "# gpu-idle-reaper settings (see: $TARGET --help)" "MODE=dry-run" "IDLE_MINUTES=120" \
  "UTIL_THRESHOLD=5" "MIN_MEM_MIB=1024" "INTERVAL=10" "EXCLUDE_GPUS=" "EXCLUDE_CONTAINERS=" >"$DEFAULTS"
for kv in "$@"; do
  k="${kv%%=*}" v="${kv#*=}"
  [[ " $KEYS " == *" $k "* && "$kv" == *=* ]] || { echo "Error: unknown setting '$kv'" >&2; exit 1; }
  [[ "$v" =~ ^[A-Za-z0-9_.,-]*$ ]] || { echo "Error: invalid value in '$kv'" >&2; exit 1; }
  if grep -q "^$k=" "$DEFAULTS"; then sed -i "s|^$k=.*|$k=$v|" "$DEFAULTS"; else echo "$k=$v" >>"$DEFAULTS"; fi
done

install -m 0755 "$SCRIPT_DIR/gpu_idle_reaper.py" "$TARGET"
cat >"$SERVICE" <<EOF
[Unit]
Description=GPU idle reaper - frees GPUs that hold a model without computing
After=network.target snap.lxd.daemon.service

[Service]
Type=simple
EnvironmentFile=$DEFAULTS
ExecStart=/usr/bin/python3 $TARGET daemon
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable gpu-idle-reaper.service >/dev/null 2>&1
systemctl restart gpu-idle-reaper.service
sleep 2
if systemctl is-active --quiet gpu-idle-reaper.service; then
  echo "[✓] gpu-idle-reaper active: $(grep -E '^(MODE|IDLE_MINUTES|EXCLUDE_GPUS|EXCLUDE_CONTAINERS)=' "$DEFAULTS" | tr '\n' ' ')"
else
  echo "[!] gpu-idle-reaper is not active: systemctl status gpu-idle-reaper" >&2
  exit 1
fi

cat <<EOF

Useful commands:
  $TARGET status                 # idle time per GPU and process
  journalctl -u gpu-idle-reaper -f
  sudo $0 install MODE=enforce   # start acting (dry-run only logs)
EOF
