#!/usr/bin/env bash
# The GB10 freezes instead of OOM-killing when the unified memory runs out. Stop the model before that happens.
# Started by qwen4-watchdog.service. The container stays stopped until 'qwenctl start'.
MIN_KB=$((6 * 1024 * 1024))
while sleep 2; do
  a=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo)
  if [ "$a" -lt "$MIN_KB" ] && [ "$(docker inspect -f '{{.State.Running}}' qwen4 2>/dev/null)" = true ]; then
    echo "MemAvailable $((a / 1024)) MiB < 6 GiB: stopping qwen4"
    docker stop -t 5 qwen4 >/dev/null 2>&1 || docker kill qwen4 >/dev/null 2>&1
    sleep 20
  fi
done
