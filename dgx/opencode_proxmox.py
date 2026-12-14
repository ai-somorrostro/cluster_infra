#!/usr/bin/env python3
"""Give OpenCode (v2) access to the Proxmox cluster through the proxmox-mcp-plus MCP server.

Usage: opencode_proxmox.py --token-id USER@REALM!TOKEN [--host HOST] [--check]

Everything goes to ~/.config/opencode/proxmox/ (MCP config with the token, mode 600, the cluster CA, log and job state)
plus two entries in opencode.jsonc: mcp.proxmox and the permission rules for its tools. The rest of opencode.jsonc is kept;
a backup is made first. The token secret comes from the PROXMOX_TOKEN_SECRET variable or from a prompt. Without a terminal
it writes a placeholder and tells you where to paste it; then run it again with --check.
"""
import argparse
import getpass
import json
import os
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from opencode_setup import dumps, members, set_member, skip, string_end, value_end  # noqa: E402

CA = Path(__file__).resolve().parent.parent / "mcp" / "proxmox" / "pve-root-ca.pem"
PLACEHOLDER = "<PASTE_THE_TOKEN_SECRET_HERE>"

# OpenCode applies the last rule that matches, so the order matters. Reading is free; anything that changes the cluster asks first; what cannot be undone is denied,
# whatever rights the token has. execute_vm_command is also off in the MCP itself (command_policy deny_all).
RULES = {
    "proxmox_*": "ask",
    "proxmox_get_*": "allow",
    "proxmox_list_*": "allow",
    "proxmox_preflight_*": "allow",
    "proxmox_poll_job": "allow",
    "proxmox_delete_*": "deny",
    "proxmox_migrate_*": "deny",
    "proxmox_restore_backup": "deny",
    "proxmox_rollback_snapshot": "deny",
    "proxmox_reset_vm": "deny",
    "proxmox_execute_vm_command": "deny",
    "proxmox_get_cluster_join_info": "deny",
}
# Shell access to the nodes bypasses all of the above: always ask.
BASH = {"ssh *": "ask", "scp *": "ask", "rsync *": "ask", "pvesh *": "ask", "qm *": "ask", "pct *": "ask"}
# Privileges that mean the token can change the cluster.
WRITE = ("VM.Allocate", "VM.PowerMgmt", "VM.Config.Disk", "Datastore.Allocate", "Sys.Modify", "Permissions.Modify", "User.Modify")


def spans(t, obj):
    """[(key, key start, value end)] of the object that opens at obj."""
    out, i = [], skip(t, obj + 1)
    while t[i] != "}":
        j = string_end(t, i)
        e = value_end(t, skip(t, skip(t, j) + 1))
        out.append((json.loads(t[i:j]), i, e))
        i = skip(t, e)
        if t[i] == ",":
            i = skip(t, i + 1)
    return out


def put_first(t, obj, items, indent, drop=()):
    """Put items at the start of the object, in this order, replacing members with the same key.
    OpenCode applies the last matching permission rule, so the order matters."""
    for key, a, e in reversed(spans(t, obj)):
        if key in items or key in drop:
            j = skip(t, e)
            if t[j] == ",":
                t = t[:a] + t[skip(t, j + 1):]
            else:  # the last member: drop the comma before it
                k = len(t[:a].rstrip()) - 1
                t = t[:k] + t[k + 1:a].rstrip() + t[e:] if t[k] == "," else t[:a] + t[e:]
    if not items:
        return t
    rest = spans(t, obj)
    body = ",".join(f'\n{indent}"{k}": {dumps(v, indent) if isinstance(v, dict) else json.dumps(v)}' for k, v in items.items())
    i = obj + 1
    return t[:i] + body + ("," if rest else "\n" + indent[2:]) + t[i:]


def api(host, auth, path):
    ctx = ssl.create_default_context(cafile=str(CA))
    r = urllib.request.Request(f"https://{host}:8006/api2/json{path}", headers={"Authorization": "PVEAPIToken=" + auth})
    return json.load(urllib.request.urlopen(r, context=ctx, timeout=10))["data"]


def check(cfg):
    c = json.loads(cfg.read_text())
    a = c["auth"]
    if a["token_value"] == PLACEHOLDER:
        sys.exit(f"Paste the token secret into {cfg} (auth.token_value) and run this again with --check")
    host, auth = c["proxmox"]["host"], f"{a['user']}!{a['token_name']}={a['token_value']}"
    try:
        nodes = sorted(n["node"] for n in api(host, auth, "/nodes"))
        perms = api(host, auth, "/access/permissions?path=/")
    except urllib.error.HTTPError as e:
        sys.exit(f"Proxmox answered {e.code}: " + ("wrong user, token ID or secret" if e.code == 401 else e.reason))
    except OSError as e:
        sys.exit(f"Cannot reach https://{host}:8006: {e}")
    root = perms.get("/", {})
    print(f"Token OK. Nodes: {', '.join(nodes)}")
    if not root:
        print("WARNING: the token sees nothing. Give it a role (PVEAuditor) on / with Propagate.")
    writes = [p for p in WRITE if root.get(p)]
    if writes:
        print(f"WARNING: this token can change the cluster ({', '.join(writes)}).\n"
              "  The OpenCode rules ask or deny, but a read-only token is the real limit: see docs/dgx.md.")
    else:
        print("Read-only token.")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--token-id", help="API token, as USER@REALM!TOKEN (e.g. qwen@pve!opencode)")
    p.add_argument("--host", default="192.168.136.238", help="any node of the cluster (default: %(default)s)")
    p.add_argument("--dir", default="~/.config/opencode", help="OpenCode config directory (default: %(default)s)")
    p.add_argument("--check", action="store_true", help="only test the token already configured")
    a = p.parse_args()
    d = Path(a.dir).expanduser().resolve()
    md = d / "proxmox"
    cfg = md / "config.json"
    if a.check:
        return check(cfg)
    if not a.token_id or "!" not in a.token_id or "@" not in a.token_id:
        p.error("--token-id USER@REALM!TOKEN is required, e.g. qwen@pve!opencode")
    user, token = a.token_id.split("!", 1)

    secret = os.environ.get("PROXMOX_TOKEN_SECRET", "").strip()
    if not secret and cfg.exists():  # running it again keeps the secret already there
        old = json.loads(cfg.read_text())["auth"]
        if old.get("user") == user and old.get("token_name") == token and old.get("token_value") != PLACEHOLDER:
            secret = old["token_value"]
    if not secret and sys.stdin.isatty():
        secret = getpass.getpass(f"Secret of {a.token_id} (empty: paste it later): ").strip()
    md.mkdir(parents=True, exist_ok=True)
    os.chmod(md, 0o700)
    shutil.copyfile(CA, md / "pve-root-ca.pem")
    conf = {
        "proxmox": {"host": a.host, "port": 8006, "verify_ssl": True, "service": "PVE"},
        "auth": {"user": user, "token_name": token, "token_value": secret or PLACEHOLDER},
        "logging": {"level": "INFO", "format": "%(asctime)s - %(name)s - %(levelname)s - %(message)s", "file": str(md / "proxmox_mcp.log")},
        "mcp": {"transport": "STDIO"},
        "security": {"dev_mode": False},
        "jobs": {"sqlite_path": str(md / "proxmox-jobs.sqlite3")},
        "command_policy": {"mode": "deny_all", "allow_patterns": [], "deny_patterns": [], "require_approval_token": False, "approval_token": None},
    }
    fd = os.open(cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, (json.dumps(conf, indent=2) + "\n").encode())
    os.close(fd)
    os.chmod(cfg, 0o600)

    oc = next((f for f in (d / "opencode.jsonc", d / "opencode.json") if f.exists()), d / "opencode.jsonc")
    if oc.exists():
        bak = oc.with_name(f"{oc.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(oc, bak)
        os.chmod(bak, 0o600)
        t = oc.read_text()
        print(f"Backup: {bak}")
    else:
        t = '{\n  "$schema": "https://opencode.ai/config.json"\n}\n'
    server = {
        "type": "local",
        "command": ["uvx", "proxmox-mcp-plus"],
        "environment": {"PROXMOX_MCP_CONFIG": str(cfg), "REQUESTS_CA_BUNDLE": str(md / "pve-root-ca.pem")},
        # OpenCode v2 otherwise hides MCP tools behind its "execute" code tool, out of reach of the rules below.
        "codemode": False,
        "timeout": {"startup": 30000},
    }
    root = skip(t, 0)
    for key in ("mcp", "permission"):
        if key not in members(t, root):
            t = set_member(t, root, key, "{}", "  ")
    mcp = members(t, root)["mcp"][0]
    t = put_first(t, mcp, {}, "    ", drop=["proxmox"])  # the old form, mcp.proxmox
    if "servers" not in members(t, members(t, root)["mcp"][0]):
        t = set_member(t, members(t, root)["mcp"][0], "servers", "{}", "    ")
    servers = members(t, members(t, root)["mcp"][0])["servers"][0]
    t = set_member(t, servers, "proxmox", dumps(server, "      "), "      ")
    perm = members(t, root)["permission"][0]
    if t[perm] != "{":
        sys.exit(f'"permission" in {oc} is not an object; edit it by hand')
    bash = members(t, perm).get("bash")
    if not bash:
        bash_rules = {}
    elif t[bash[0]] == "{":
        old = {k: json.loads(t[a:b]) for k, (a, b) in members(t, bash[0]).items()}
        bash_rules = {k: old.pop(k) for k in ["*"] if k in old} | old  # the catch-all first, or it overrides the rest
    else:  # one action for every command: keep it as the default
        bash_rules = {"*": json.loads(t[bash[0]:bash[1]])}
    t = put_first(t, perm, {**RULES, "bash": {}}, "    ")
    t = put_first(t, members(t, members(t, root)["permission"][0])["bash"][0], {**bash_rules, **BASH}, "      ")
    members(t, root)  # still well formed
    oc.write_text(t)
    print(f"Written: {oc} (mcp.proxmox, permission)")
    if secret:
        check(cfg)
    else:
        print(f"Paste the token secret into {cfg}, in auth.token_value, and run: {sys.argv[0]} --check")


if __name__ == "__main__":
    main()
