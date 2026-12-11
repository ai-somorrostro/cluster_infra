#!/usr/bin/env bash
# Install qwenctl, the OpenCode configurator and the memory watchdog on the DGX Spark, for one user, without sudo.
# Usage: dgx/install.sh USER@HOST      (the user must be in the docker group)
set -euo pipefail
case "${1:-}" in ''|-h|--help) sed -n '2,3s/^# //p' "$0"; exit 0 ;; esac
here=$(cd "$(dirname "$0")" && pwd)
ssh "$1" 'mkdir -p ~/qwen4/install ~/.local/bin ~/.config/systemd/user'
scp -q "$here"/{qwenctl.sh,qwen4-watchdog.sh,qwen4-watchdog.service,opencode_setup.py} "${1}:qwen4/install/"
ssh "$1" 'set -e; cd ~/qwen4/install
  install -m 755 qwenctl.sh ~/.local/bin/qwenctl
  install -m 755 qwen4-watchdog.sh ~/.local/bin/qwen4-watchdog
  install -m 755 opencode_setup.py ~/qwen4/opencode_setup.py
  install -m 644 qwen4-watchdog.service ~/.config/systemd/user/
  export XDG_RUNTIME_DIR=/run/user/$(id -u)
  loginctl enable-linger   # keeps it running without a session, and after a reboot
  systemctl --user daemon-reload
  systemctl --user enable qwen4-watchdog
  systemctl --user restart qwen4-watchdog
  echo "linger: $(loginctl show-user "$(id -un)" -p Linger --value) · watchdog: $(systemctl --user is-active qwen4-watchdog)"'
echo "Installed. On the Spark: qwenctl models | qwenctl fetch MODEL | qwenctl start"
