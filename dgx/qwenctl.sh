#!/usr/bin/env bash
# qwenctl: run Qwen4-35B-A3B with vLLM on the DGX Spark. Runs ON the Spark (dgx/install.sh puts it there).
# Settings: ~/qwen4/qwen.conf (created with the defaults on first use). API key: ~/qwen4/api.env (mode 600).
set -euo pipefail

DIR="$HOME/qwen4"; CONF="$DIR/qwen.conf"; ENVF="$DIR/api.env"; MODELS="$HOME/models"; NAME=qwen4
# Pinned: the arm64 release image of 2026-12-04. The :qwen4 tags move.
IMAGE=vllm/vllm-openai@sha256:d835af2c76ac370346ada7d8e8e61152fbf0a401b03f7732be3039fb49951d67

# name | Hugging Face repository | revision | what it is
PRESETS='hisyamn-nvfp4|HisyamN/Qwen4-35B-A3B-NVFP4|99bb3c1bcabb054af4c1673b5a896e140554e699|4-bit, fastest (default)
radixark-nvfp4|RadixArk/Qwen4-35B-A3B-NVFP4|main|4-bit experts, the rest BF16
qwen-fp8|Qwen/Qwen4-35B-A3B-FP8|main|8-bit, official Qwen release, slower'

usage() {
  cat <<USAGE
Usage: qwenctl COMMAND
  start [MODEL]   start the server (MODEL: a name from 'qwenctl models'; it is remembered)
  stop            stop it and free the memory (it stays stopped after a reboot)
  restart         stop and start with the settings in $CONF
  status          model, health, memory and load
  logs [N]        last N log lines (default 40) and follow
  models          models available, and which ones are downloaded
  fetch MODEL     download a model
  key             print the API key
  config          edit $CONF
USAGE
}

defaults() {
  MODEL=hisyamn-nvfp4; PORT=8000; SERVED_NAME=qwen4-35b-a3b
  CONTEXT=262144; GPU_UTIL=0.72; MAX_SEQS=16; MTP_TOKENS=2; ENGRAM=gpu
}

load_conf() {
  mkdir -p "$DIR/cache"
  defaults
  if [ ! -f "$CONF" ]; then
    cat > "$CONF" <<CONF
MODEL=$MODEL          # see: qwenctl models
PORT=$PORT
SERVED_NAME=$SERVED_NAME
CONTEXT=$CONTEXT              # tokens per request, up to 1048576
GPU_UTIL=$GPU_UTIL              # share of the unified memory vLLM takes. Do not go above 0.80: the GB10 freezes
MAX_SEQS=$MAX_SEQS                # requests at once
MTP_TOKENS=$MTP_TOKENS               # speculative tokens: 2 is the fastest for 1-4 sessions, 0 turns it off
ENGRAM=$ENGRAM                 # n-gram table (20 GB): gpu (fastest) or disk (more room for context)
CONF
  fi
  # shellcheck source=/dev/null
  . "$CONF"
  if [ ! -s "$ENVF" ]; then
    (umask 077; printf 'VLLM_API_KEY=sk-%s\n' "$(head -c 24 /dev/urandom | base64 | tr -d '/+=')" > "$ENVF")
  fi
}

preset() { printf '%s\n' "$PRESETS" | awk -F'|' -v m="$1" '$1==m{print; f=1} END{exit !f}'; }

cmd_models() {
  local n repo rev what mark size
  while IFS='|' read -r n repo rev what; do
    mark=" "; [ "$n" = "$MODEL" ] && mark="*"
    size="not downloaded"; [ -f "$MODELS/$n/config.json" ] && size=$(du -sh "$MODELS/$n" | cut -f1)
    printf '%s %-16s %-15s %s\n' "$mark" "$n" "$size" "$what"
  done <<< "$PRESETS"
}

cmd_fetch() {
  local p repo rev
  p=$(preset "${1:?which model? see: qwenctl models}") || { echo "unknown model: $1" >&2; exit 1; }
  IFS='|' read -r _ repo rev _ <<< "$p"
  mkdir -p "$MODELS/$1"
  docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e HF_HUB_DISABLE_TELEMETRY=1 \
    -v "$MODELS/$1:/out" --entrypoint hf "$IMAGE" download "$repo" --revision "$rev" --local-dir /out
}

cmd_start() {
  if [ -n "${1:-}" ]; then
    preset "$1" >/dev/null || { echo "unknown model: $1 (see: qwenctl models)" >&2; exit 1; }
    MODEL=$1; sed -i "s/^MODEL=[^ #]*/MODEL=$1/" "$CONF"
  fi
  [ -f "$MODELS/$MODEL/config.json" ] || { echo "$MODEL is not downloaded: qwenctl fetch $MODEL" >&2; exit 1; }
  local en spec=()
  case "$ENGRAM" in
    gpu) en='{"cpu_offload":false}' ;;
    disk) en='{"disk_offload":true}' ;;
    *) echo "ENGRAM must be gpu or disk" >&2; exit 1 ;;
  esac
  if [ "$MTP_TOKENS" -gt 0 ]; then
    local dyn=""
    [ "$MTP_TOKENS" -lt 2 ] || dyn=",\"num_speculative_tokens_per_batch_size\":[[1,4,$MTP_TOKENS],[5,$MAX_SEQS,1]]"
    spec=(--speculative-config "{\"method\":\"mtp\",\"num_speculative_tokens\":$MTP_TOKENS,\"index_share_for_mtp_iteration\":true,\"draft_lm_head_quantization\":\"nvfp4\"$dyn}")
  fi
  local moe=(); [ "$MODEL" != qwen-fp8 ] || moe=(--moe-backend marlin)
  if docker rm -f "$NAME" >/dev/null 2>&1; then sleep 5; fi
  docker run -d --name "$NAME" --gpus all --ipc=host --network host --restart unless-stopped \
    --cpuset-cpus=5-9,15-19 --log-opt max-size=50m --log-opt max-file=3 \
    --env-file "$ENVF" -e VLLM_USE_RUST_FRONTEND=1 -e VLLM_ENGINE_READY_TIMEOUT_S=1800 \
    -e VLLM_NO_USAGE_STATS=1 -e DO_NOT_TRACK=1 -e HF_HUB_OFFLINE=1 -e HF_HUB_DISABLE_TELEMETRY=1 \
    -v "$MODELS/$MODEL":/models/qwen4:ro -v "$DIR/cache":/root/.cache \
    "$IMAGE" /models/qwen4 \
    --served-model-name "$SERVED_NAME" --host 0.0.0.0 --port "$PORT" \
    --trust-remote-code --enable-prefix-caching --enable-prompt-tokens-details \
    --gpu-memory-utilization "$GPU_UTIL" --max-model-len "$CONTEXT" --max-num-seqs "$MAX_SEQS" \
    --max-num-batched-tokens 8192 --async-scheduling-depth 3 \
    --kv-cache-dtype fp8 --attention-config.indexer_kv_dtype fp8 \
    --enable-auto-tool-choice --tool-call-parser qwen4 --reasoning-parser qwen4 \
    --engram-config "$en" "${spec[@]}" "${moe[@]}" >/dev/null
  echo "Starting $MODEL (2-5 minutes)..."
  for _ in $(seq 1 240); do
    if curl -sf -m 3 "http://127.0.0.1:$PORT/health" >/dev/null; then
      echo "Ready: http://$(hostname -I | awk '{print $1}'):$PORT/v1  (model: $SERVED_NAME)"; return 0
    fi
    if [ "$(docker inspect -f '{{.RestartCount}}' "$NAME" 2>/dev/null || echo 1)" != 0 ]; then
      echo "It failed to start. Last lines of the log:" >&2; docker logs --tail 25 "$NAME" >&2 || true
      docker rm -f "$NAME" >/dev/null 2>&1 || true; exit 1
    fi
    sleep 5
  done
  echo "Still not ready after 20 minutes: qwenctl logs" >&2; exit 1
}

cmd_status() {
  local st m; st=$(docker inspect -f '{{.State.Status}}' "$NAME" 2>/dev/null || echo "not created")
  echo "model:    $MODEL"; echo "server:   $st"
  if [ "$st" = running ]; then
    curl -sf -m 3 "http://127.0.0.1:$PORT/health" >/dev/null && echo "health:   ready" || echo "health:   starting or not answering"
    m=$(curl -s -m 3 "http://127.0.0.1:$PORT/metrics" || true)
    printf '%s\n' "$m" | awk '/^vllm:num_requests_running/{print "running:  " $2 " requests"} /^vllm:num_requests_waiting\{/{print "waiting:  " $2 " requests"} /^vllm:kv_cache_usage_perc/{printf "context:  %.0f%% of the cache in use\n", $2*100}'
  fi
  awk '/^MemTotal/{t=$2} /^MemAvailable/{a=$2} END{printf "memory:   %.0f of %.0f GiB free\n", a/1048576, t/1048576}' /proc/meminfo
  XDG_RUNTIME_DIR="/run/user/$(id -u)" systemctl --user is-active --quiet qwen4-watchdog && echo "watchdog: active" || echo "watchdog: NOT active"
}

cmd=${1:-help}; shift || true
case "$cmd" in
  help|-h|--help) usage; exit 0 ;;
esac
load_conf
case "$cmd" in
  start)   cmd_start "${1:-}" ;;
  restart) cmd_start ;;
  stop)    docker stop -t 20 "$NAME" >/dev/null && echo "Stopped." ;;
  status)  cmd_status ;;
  logs)    docker logs --tail "${1:-40}" -f "$NAME" ;;
  models)  cmd_models ;;
  fetch)   cmd_fetch "${1:-}" ;;
  key)     sed -n 's/^VLLM_API_KEY=//p' "$ENVF" ;;
  config)  "${EDITOR:-nano}" "$CONF"; echo "Apply it with: qwenctl restart" ;;
  *)       usage >&2; exit 1 ;;
esac
