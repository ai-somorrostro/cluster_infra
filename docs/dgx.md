# Qwen4-35B-A3B on the DGX Spark

The DGX Spark (`yojamba`, 192.168.136.170) serves Qwen4-35B-A3B with vLLM as an OpenAI-compatible API on port 8000, for coding
agents such as OpenCode. It is not a Proxmox node.

| File | Where it runs | What it does |
|---|---|---|
| `dgx/install.sh USER@HOST` | your machine | installs everything below on the Spark, without sudo |
| `dgx/qwenctl.sh` | the Spark (`~/.local/bin/qwenctl`) | starts, stops and configures the server, changes the model |
| `dgx/qwen4-watchdog.*` | the Spark (systemd user service) | stops the model before the memory runs out |
| `dgx/opencode_setup.py` | your machine | configures OpenCode v2 |

## The server

```bash
qwenctl status            # model, health, memory, requests
qwenctl start [MODEL]     # 2-5 minutes; it comes back by itself after a reboot
qwenctl stop              # frees about 90 GB; it stays stopped
qwenctl models            # which models there are
qwenctl config            # context, memory, speculative tokens; apply with qwenctl restart
qwenctl key               # API key
```

The server takes about 90 GB of the unified memory as soon as it starts, used or not. Stop it before using the GPU for
something else. **The GB10 freezes instead of killing the process when the memory runs out**, so the watchdog stops the
server below 6 GiB free.

## OpenCode

On any machine that reaches the Spark (VPN included):

```bash
scp iab4@192.168.136.170:qwen4/opencode_setup.py .
python3 opencode_setup.py       # asks for the API key: ssh iab4@192.168.136.170 .local/bin/qwenctl key
opencode
```

It checks the connection first, keeps the rest of `opencode.jsonc` and makes a backup. The key goes to its own file (mode 600).

- **Reasoning:** `high` by default; pick another with `--model yojamba/qwen4-35b-a3b#low` (`none`, `low`, `high`, `xhigh`).
  `medium` does not exist in Qwen4: vLLM answers HTTP 400.
- **`thinking_token_budget` must stay.** Without it one turn can think until the output limit (measured: 32,768 tokens,
  7 minutes). vLLM cuts the thinking at that number and the model goes on with the answer.

## Why this setup

vLLM with a 4-bit NVFP4 checkpoint, an FP8 context cache and the model's own MTP drafts. Measured on 2026-12-11:

| | 1 session | 2 | 3 |
|---|---|---|---|
| Text, tokens/s in total | 78 | 126 | 163 |
| Code, tokens/s | 93 | | |
| Agent with ~30K tokens of context: tokens/s per session | 74 | 62 | 52 |
| Agent: first token on later turns | 0.4 s | 0.6 s | 0.6 s |

Cold prompts are read at about 7,000 tokens/s. The cache holds about 2.8M tokens, ten full sessions of 262K.

Real OpenCode tasks, three at once, checked with hidden tests (one run each):

| Task | `high` | `low` |
|---|---|---|
| Persistent key-value server from scratch | 17/17, 21 min | 17/17 (in the wrong folder), 27 min |
| Seven bugs in about 6,700 lines | 8/8, 12 min | 7/8, 18 min |
| Questions across 335 files | 6/6, 6 min | 6/6, 13 min |

No tool-call loops were seen ([vLLM #72149](https://github.com/vllm-project/vllm/issues/72149) reports them).
Not compared yet: the official FP8 checkpoint, which the published benchmarks put at about 47 tokens/s.

`--kv-cache-dtype nvfp4` does not start on the GB10; keep `fp8`.
