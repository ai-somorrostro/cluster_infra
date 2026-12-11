#!/usr/bin/env python3
"""Add the Qwen4 server of the DGX Spark to OpenCode (v2) on this machine.

Usage: opencode_setup.py [--host HOST[:PORT]] [--effort low|high|xhigh|none] [--no-default] [--dry-run]
The API key comes from --key-file, from the QWEN_API_KEY variable or from a prompt. It is stored in its own file with mode 600
and never in opencode.jsonc. The rest of opencode.jsonc (comments included) is kept; a backup is made first.
"""
import argparse
import getpass
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MODEL = "qwen4-35b-a3b"
BUDGET = {"low": 2048, "high": 8192, "xhigh": 16384}


# --- minimal JSONC editing: replaces or inserts one member of an object, keeps everything else as it is
def skip(t, i):
    while i < len(t):
        if t[i].isspace():
            i += 1
        elif t.startswith("//", i):
            j = t.find("\n", i)
            i = len(t) if j < 0 else j
        elif t.startswith("/*", i):
            i = t.index("*/", i) + 2
        else:
            break
    return i


def string_end(t, i):
    i += 1
    while t[i] != '"':
        i += 2 if t[i] == "\\" else 1
    return i + 1


def value_end(t, i):
    if t[i] == '"':
        return string_end(t, i)
    if t[i] in "{[":
        depth = 0
        while True:
            i = skip(t, i)
            if t[i] == '"':
                i = string_end(t, i)
                continue
            depth += (t[i] in "{[") - (t[i] in "}]")
            i += 1
            if depth == 0:
                return i
    while t[i] not in ",}]" and not t[i].isspace():
        i += 1
    return i


def members(t, i):
    """{key: (value start, value end)} of the object that opens at i."""
    out = {}
    i = skip(t, i + 1)
    while t[i] != "}":
        j = string_end(t, i)
        key = json.loads(t[i:j])
        v = skip(t, skip(t, j) + 1)
        e = value_end(t, v)
        out[key] = (v, e)
        i = skip(t, e)
        if t[i] == ",":
            i = skip(t, i + 1)
    return out


def set_member(t, obj, key, text, indent):
    m = members(t, obj)
    if key in m:
        a, b = m[key]
        return t[:a] + text + t[b:]
    return t[: obj + 1] + f'\n{indent}"{key}": {text}' + ("," if m else "\n" + indent[2:]) + t[obj + 1 :]


def dumps(obj, indent):
    return json.dumps(obj, indent=2, ensure_ascii=False).replace("\n", "\n" + indent)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default="192.168.136.170:8000", help="address of the server (default: %(default)s)")
    p.add_argument("--provider", default="yojamba", help="provider name inside OpenCode (default: %(default)s)")
    p.add_argument("--effort", choices=["none", "low", "high", "xhigh"], default="high", help="default reasoning (default: %(default)s)")
    p.add_argument("--no-default", action="store_true", help="do not make it the default model")
    p.add_argument("--key-file", help="file with the API key")
    p.add_argument("--dir", default="~/.config/opencode", help="OpenCode config directory (default: %(default)s)")
    p.add_argument("--dry-run", action="store_true", help="show what would be written")
    a = p.parse_args()
    d = Path(a.dir).expanduser()
    keyf = d / f"{a.provider}.key"
    base = f"http://{a.host if ':' in a.host else a.host + ':8000'}/v1"

    body = {"temperature": 1.0, "top_p": 0.95, "top_k": 20}
    # Without thinking_token_budget one turn can think until the output limit (measured: 32768 tokens, 7 minutes).
    provider = {
        "name": f"DGX Spark ({a.provider})",
        "package": "@opencode/ai/providers/openai-compatible",
        "settings": {"baseURL": base, "apiKey": "{file:%s}" % keyf},
        "models": {MODEL: {
            "name": "Qwen4 35B A3B",
            "capabilities": {"tools": True, "input": ["text"], "output": ["text"], "reasoning": {"supported": True, "effort": ["low", "high", "xhigh"]}},
            "settings": {"reasoningEffort": a.effort},  # never "medium": vLLM answers HTTP 400
            "body": {**body, "thinking_token_budget": BUDGET.get(a.effort, BUDGET["high"])},
            "variants": [{"id": "none", "settings": {"reasoningEffort": "none"}}]
            + [{"id": k, "settings": {"reasoningEffort": k}, "body": {"thinking_token_budget": v}} for k, v in BUDGET.items()],
            "compatibility": {"reasoningField": "reasoning"},
            "limit": {"context": 262144, "output": 32768},
        }},
    }
    if a.dry_run:
        print(f"{d}/opencode.jsonc, providers.{a.provider}:\n" + dumps(provider, ""))
        return

    key = Path(a.key_file).expanduser().read_text().strip() if a.key_file else os.environ.get("QWEN_API_KEY", "")
    if not key and keyf.exists():
        key = keyf.read_text().strip()
    if not key:
        key = getpass.getpass("API key (on the Spark: qwenctl key): ").strip()
    try:
        r = urllib.request.Request(base + "/models", headers={"Authorization": "Bearer " + key})
        ids = [m["id"] for m in json.load(urllib.request.urlopen(r, timeout=8))["data"]]
        print(f"Connected to {base}: {', '.join(ids)}")
    except urllib.error.HTTPError as e:
        sys.exit(f"{base} answered {e.code}: " + ("wrong API key" if e.code == 401 else e.reason))
    except OSError as e:
        sys.exit(f"Cannot reach {base}: {e}. Is the server running (qwenctl status)?")

    d.mkdir(parents=True, exist_ok=True)
    if not keyf.exists() or keyf.read_text().strip() != key:
        fd = os.open(keyf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, key.encode())
        os.close(fd)
    os.chmod(keyf, 0o600)

    conf = next((f for f in (d / "opencode.jsonc", d / "opencode.json") if f.exists()), d / "opencode.jsonc")
    if conf.exists():
        bak = conf.with_name(f"{conf.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(conf, bak)
        os.chmod(bak, 0o600)  # the config may hold tokens
        t = conf.read_text()
        print(f"Backup: {bak}")
    else:
        t = '{\n  "$schema": "https://opencode.ai/config.json"\n}\n'
    root = skip(t, 0)
    if "providers" not in members(t, root):
        t = set_member(t, root, "providers", "{}", "  ")
    t = set_member(t, members(t, root)["providers"][0], a.provider, dumps(provider, "    "), "    ")
    if not a.no_default:
        t = set_member(t, root, "model", json.dumps(f"{a.provider}/{MODEL}"), "  ")
    members(t, root)  # still well formed
    conf.write_text(t)
    print(f"Written: {conf}\nStart it with: opencode" + (f" --model {a.provider}/{MODEL}" if a.no_default else ""))


if __name__ == "__main__":
    main()
