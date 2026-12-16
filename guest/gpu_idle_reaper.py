#!/usr/bin/env python3
"""gpu_idle_reaper.py - Frees GPUs that hold a model in memory but have not computed for a long time.

Runs INSIDE a GPU VM that hosts LXD containers (normally as the gpu-idle-reaper
systemd service, see install_gpu_idle_reaper.sh). It does not depend on the
inference engine (vLLM, Ollama, llama.cpp, a notebook...): it only looks at the
GPU and at the processes that hold GPU memory.

Every --interval seconds it samples, for every GPU, the utilization and the
processes that use it (nvidia-smi). A process is "idle" when its GPU has stayed
below --util-threshold % for --idle-minutes, counted from the last busy sample
or from the moment the process was first seen, whichever is later.

What it does with an idle process depends on where it runs (from its cgroup):
  - Docker container inside the LXD container -> docker stop (Docker does not
    restart a container that was stopped by hand, whatever its restart policy)
  - main process of a systemd service in the container -> systemctl stop
  - anything else -> the whole job that holds the GPU: SIGTERM to its root,
    and SIGKILL to whatever is left of it 30 s later

The job is found without knowing the engine: from the GPU process, go up the
process tree while the parent is in the same process group (what a shell or a
launcher starts as one job), and stop before a session leader (a shell, a tmux
pane, an SSH session or an editor terminal, all of which have a terminal; or the
main process of a systemd service), the container init, or a process that also
has other sessions below it (an editor server, a terminal multiplexer). A
process that leads its own session without a terminal (Jupyter kernel, setsid
daemon) is the root of its job. So "vllm serve" is stopped together with its engine process, an
orphaned "nohup" server or a Jupyter kernel alone, and the runner of a server
that is a service (Ollama) alone, leaving the server running.

Safety rules:
  - only processes inside LXD containers are touched, never host processes;
  - GPUs in MIG mode are skipped (nvidia-smi gives no per-instance
    utilization; per-instance measurement through DCGM is not implemented);
  - excluded GPUs (index) and containers are never touched;
  - processes under --min-mem-mib are ignored;
  - --mode dry-run (the default) only logs what it would do.

Every decision goes to stdout (the journal, which Alloy ships to Loki). In
enforce mode the container also gets a line in /var/log/gpu-idle-reaper.log,
shown at login by /etc/profile.d/zz-gpu-idle-reaper.sh.

Usage:
  gpu_idle_reaper.py daemon [options]     # the service
  gpu_idle_reaper.py status               # current idle time per GPU and process
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time

STATUS_FILE = "/run/gpu-idle-reaper/status.json"
CONTAINER_LOG = "/var/log/gpu-idle-reaper.log"
CONTAINER_PROFILE = "/etc/profile.d/zz-gpu-idle-reaper.sh"
PROFILE_SNIPPET = """# gpu-idle-reaper: show what was stopped in the last 7 days
if [ -s %(log)s ] && [ -n "$(find %(log)s -mtime -7 2>/dev/null)" ]; then
  echo
  echo "GPU processes stopped for being idle (last entries, %(log)s):"
  tail -n 3 %(log)s
  echo
fi
""" % {"log": CONTAINER_LOG}
TERM_GRACE = 30
RESPAWN_WINDOW = 900


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


def run(cmd, timeout=60):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def lxc_cmd():
    for c in ("/snap/bin/lxc", "/usr/bin/lxc"):
        if os.path.exists(c):
            return c
    return "lxc"


def query_gpus():
    """{uuid: {index, mig, util, mem}} or None if nvidia-smi fails."""
    rc, out, _ = run(["nvidia-smi", "--query-gpu=index,uuid,mig.mode.current,utilization.gpu,memory.used",
                      "--format=csv,noheader,nounits"])
    if rc != 0:
        return None
    gpus = {}
    for line in out.splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) < 5:
            continue
        util = int(f[3]) if f[3].isdigit() else None
        gpus[f[1]] = {"index": int(f[0]), "mig": f[2] == "Enabled", "util": util,
                      "mem": int(f[4]) if f[4].isdigit() else 0}
    return gpus


def query_procs():
    """[(gpu_uuid, pid, mem_mib)] or None if nvidia-smi fails."""
    rc, out, _ = run(["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,used_memory",
                      "--format=csv,noheader,nounits"])
    if rc != 0:
        return None
    procs = []
    for line in out.splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) >= 3 and f[1].isdigit():
            procs.append((f[0], int(f[1]), int(f[2]) if f[2].isdigit() else 0))
    return procs


def proc_info(pid):
    """Where a host PID runs: container, docker id, systemd unit, PID inside the container."""
    info = {"container": None, "docker": None, "unit": None, "cpid": None, "comm": "?"}
    try:
        with open(f"/proc/{pid}/cgroup") as fh:
            cg = fh.read()
        with open(f"/proc/{pid}/comm") as fh:
            info["comm"] = fh.read().strip()
        with open(f"/proc/{pid}/status") as fh:
            for line in fh:
                if line.startswith("NSpid:"):
                    ns = line.split()[1:]
                    if len(ns) >= 2:
                        info["cpid"] = int(ns[1])
    except OSError:
        return None
    m = re.search(r"lxc\.payload\.([^/\s]+)(/\S*)?", cg)
    if not m:
        return info
    info["container"] = m.group(1)
    inner = m.group(2) or ""
    d = re.search(r"docker[-/]([0-9a-f]{64})", inner)
    if d:
        info["docker"] = d.group(1)
    else:
        u = re.search(r"^/system\.slice/([^/]+\.service)", inner)
        if u:
            info["unit"] = u.group(1)
    return info


def ps_table():
    """{pid: (ppid, pgid, sid, comm, tty)} of every process."""
    table = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as fh:
                s = fh.read()
        except OSError:
            continue
        comm = s[s.find("(") + 1:s.rfind(")")]
        f = s[s.rfind(")") + 2:].split()
        table[int(d)] = (int(f[1]), int(f[2]), int(f[3]), comm, int(f[4]))
    return table


def container_of(pid):
    try:
        with open(f"/proc/{pid}/cgroup") as fh:
            m = re.search(r"lxc\.payload\.([^/\s]+)", fh.read())
        return m.group(1) if m else None
    except OSError:
        return None


def is_container_init(pid):
    try:
        with open(f"/proc/{pid}/status") as fh:
            for line in fh:
                if line.startswith("NSpid:"):
                    ns = line.split()[1:]
                    return len(ns) >= 2 and ns[-1] == "1"
    except OSError:
        pass
    return False


def is_service(pid):
    """True if the process is in the cgroup of a systemd system service."""
    try:
        with open(f"/proc/{pid}/cgroup") as fh:
            return re.search(r"/system\.slice/[^/]+\.service\s*$", fh.read(), re.M) is not None
    except OSError:
        return False


def is_boundary(pid, table):
    """A session leader that is not part of a job: an interactive shell (it has a
    terminal: SSH, tmux, editor terminals) or a systemd service (Ollama server...).
    A session leader without terminal outside services (a Jupyter kernel, a
    setsid/nohup daemon) is the job itself."""
    return table[pid][2] == pid and (table[pid][4] != 0 or is_service(pid))


def find_job(pid):
    """(root pid, [pids of the job]) for a GPU process: see the module docstring."""
    table = ps_table()
    kids = {}
    for q, (pp, *_rest) in table.items():
        kids.setdefault(pp, []).append(q)

    def subtree(r):
        out, todo = [], [r]
        while todo:
            q = todo.pop()
            out.append(q)
            todo.extend(kids.get(q, []))
        return out

    if pid not in table:
        return pid, [pid]
    container = container_of(pid)
    cur = pid
    while True:
        if table[cur][2] == cur:
            break  # cur leads its own session: nothing above belongs to the job
        parent = table[cur][0]
        if parent <= 1 or parent not in table:
            break
        if container_of(parent) != container or is_container_init(parent):
            break
        if is_boundary(parent, table) or table[parent][1] != table[cur][1]:
            break  # interactive shell or service, or another process group
        if any(table[q][2] == q for q in subtree(parent) if q not in (pid, parent)):
            break  # it also holds other sessions (editor server, tmux...)
        cur = parent
    return cur, subtree(cur)


def comm_of(pid):
    try:
        with open(f"/proc/{pid}/comm") as fh:
            return fh.read().strip()
    except OSError:
        return "?"


def fmt_age(s):
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


class Reaper:
    def __init__(self, a):
        self.a = a
        self.lxc = lxc_cmd()
        self.gpu_busy = {}      # uuid -> last time the GPU was busy (or the reaper started)
        self.first_seen = {}    # pid -> first time seen on a GPU
        self.done = {}          # pid -> time it was handled (acted on or reported in dry-run)
        self.recent = []        # (time, container) of actions, to spot respawns
        self.start = time.time()

    def plan(self, pid, info):
        """The action for an idle process: (kind, argument, description)."""
        where = info["container"]
        if info["docker"]:
            return "docker-stop", info["docker"], f"docker container {info['docker'][:12]} in {where}"
        if info["unit"]:
            rc, out, _ = run([self.lxc, "exec", where, "--", "systemctl", "show", "-p", "MainPID",
                              "--value", info["unit"]], timeout=30)
            if rc == 0 and out.strip().isdigit() and int(out.strip()) == info["cpid"]:
                return "systemctl-stop", info["unit"], f"service {info['unit']} in {where}"
        root, members = find_job(pid)
        extra = f", {len(members)} processes" if len(members) > 1 else ""
        return "kill", (root, members), f"{comm_of(root)} (pid {root}{extra}) in {where}"

    def act(self, kind, arg, info):
        c = info["container"]
        if kind == "docker-stop":
            rc, _, err = run([self.lxc, "exec", c, "--", "docker", "stop", "-t", str(TERM_GRACE), arg], timeout=120)
            return rc == 0, err.strip()
        if kind == "systemctl-stop":
            rc, _, err = run([self.lxc, "exec", c, "--", "systemctl", "stop", arg], timeout=120)
            return rc == 0, err.strip()
        root, members = arg
        # remember who they are, so a reused PID is never killed
        ident = {q: comm_of(q) for q in members}
        alive = lambda: [q for q in members if os.path.exists(f"/proc/{q}") and comm_of(q) == ident[q]]
        try:
            os.kill(root, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as e:
            return False, str(e)
        for _ in range(TERM_GRACE):
            time.sleep(1)
            if not alive():
                return True, ""
        left = alive()
        for q in left:
            try:
                os.kill(q, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(1)
        return not alive(), f"needed SIGKILL for {len(left)} of {len(members)} processes"

    def notify(self, info, text):
        c = info["container"]
        line = time.strftime("%Y-%m-%d %H:%M ") + text + "\n"
        try:
            subprocess.run([self.lxc, "exec", c, "--", "sh", "-c", f"cat >> {CONTAINER_LOG}"],
                           input=line, text=True, capture_output=True, timeout=30)
            subprocess.run([self.lxc, "exec", c, "--", "sh", "-c", f"test -f {CONTAINER_PROFILE} || cat > {CONTAINER_PROFILE}"],
                           input=PROFILE_SNIPPET, text=True, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            log(f"WARN could not write the notice in {c}: {e}")

    def tick(self):
        now = time.time()
        gpus, procs = query_gpus(), query_procs()
        if gpus is None or procs is None:
            log("WARN nvidia-smi failed, skipping this sample")
            return
        status = {"time": int(now), "mode": self.a.mode, "gpus": []}
        live = set()
        for uuid, g in gpus.items():
            if uuid not in self.gpu_busy or g["util"] is None or g["util"] >= self.a.util_threshold:
                self.gpu_busy[uuid] = now
            gs = {"index": g["index"], "util": g["util"], "mem_mib": g["mem"], "mig": g["mig"],
                  "excluded": g["index"] in self.a.exclude_gpus,
                  "idle_s": int(now - self.gpu_busy[uuid]), "procs": []}
            status["gpus"].append(gs)
            for (pu, pid, mem) in procs:
                if pu != uuid:
                    continue
                live.add(pid)
                self.first_seen.setdefault(pid, now)
                if self.done.get(pid, now) < self.gpu_busy[uuid]:
                    self.done.pop(pid)  # the GPU computed again since: eligible again
                info = proc_info(pid)
                if info is None:
                    continue
                idle = now - max(self.gpu_busy[uuid], self.first_seen[pid])
                skip = None
                if g["mig"]:
                    skip = "MIG"
                elif gs["excluded"]:
                    skip = "excluded GPU"
                elif not info["container"]:
                    skip = "host process"
                elif info["container"] in self.a.exclude_containers:
                    skip = "excluded container"
                elif mem < self.a.min_mem_mib:
                    skip = "small"
                gs["procs"].append({"pid": pid, "comm": info["comm"], "container": info["container"],
                                    "docker": (info["docker"] or "")[:12], "unit": info["unit"],
                                    "mem_mib": mem, "idle_s": int(idle), "skip": skip})
                if skip or idle < self.a.idle_minutes * 60 or pid in self.done:
                    continue
                self.handle(pid, info, mem, idle, g["index"])
        for pid in list(self.first_seen):
            if pid not in live:
                self.first_seen.pop(pid, None)
                self.done.pop(pid, None)
        # a new GPU process in a container shortly after acting on it: something restarted it
        for t, c, seen in list(self.recent):
            if now - t > RESPAWN_WINDOW:
                self.recent.remove((t, c, seen))
                continue
            new = [p for p in live if p not in seen and (proc_info(p) or {}).get("container") == c]
            if new:
                log(f"WARN {c}: new GPU process {new} {int(now - t)} s after stopping one (restarted by something?)")
                self.recent.remove((t, c, seen))
        try:
            os.makedirs(os.path.dirname(STATUS_FILE), exist_ok=True)
            with open(STATUS_FILE + ".tmp", "w") as fh:
                json.dump(status, fh)
            os.replace(STATUS_FILE + ".tmp", STATUS_FILE)
        except OSError:
            pass

    def handle(self, pid, info, mem, idle, index):
        now = time.time()
        self.done[pid] = now
        if not os.path.exists(f"/proc/{pid}"):
            return  # already gone with another job of the same tick
        kind, arg, what = self.plan(pid, info)
        desc = f"GPU {index}: {what}, {mem} MiB, GPU idle for {fmt_age(idle)}"
        if self.a.mode != "enforce":
            log(f"DRY-RUN would {kind} {desc}")
            return
        log(f"ACTION {kind} {desc}")
        ok, err = self.act(kind, arg, info)
        log(("OK " if ok else "ERROR ") + f"{kind} {what}" + (f": {err}" if err else ""))
        if ok:
            self.notify(info, f"{what.replace(' in ' + info['container'], '')} stopped: it held "
                              f"{mem} MiB of GPU {index} without using the GPU for {fmt_age(idle)}.")
            gpus = query_procs() or []
            self.recent.append((now, info["container"], {p for _, p, _ in gpus}))


def cmd_status():
    try:
        with open(STATUS_FILE) as fh:
            st = json.load(fh)
    except OSError:
        sys.exit(f"No status yet ({STATUS_FILE}): is the gpu-idle-reaper service running?")
    print(f"mode: {st['mode']}   sample: {time.strftime('%H:%M:%S', time.localtime(st['time']))}")
    for g in sorted(st["gpus"], key=lambda x: x["index"]):
        flags = " MIG" if g["mig"] else ""
        flags += " excluded" if g["excluded"] else ""
        print(f"GPU {g['index']}: util {g['util']} %, {g['mem_mib']} MiB, idle {fmt_age(g['idle_s'])}{flags}")
        for p in g["procs"]:
            where = p["container"] or "host"
            extra = f" docker {p['docker']}" if p["docker"] else (f" {p['unit']}" if p["unit"] else "")
            skip = f"  [{p['skip']}]" if p["skip"] else ""
            print(f"   pid {p['pid']:<8} {p['comm']:<16} {where}{extra}  {p['mem_mib']} MiB  "
                  f"idle {fmt_age(p['idle_s'])}{skip}")


def csv_list(s, conv=str):
    return [conv(x.strip()) for x in s.split(",") if x.strip()] if s else []


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["daemon", "status"])
    ap.add_argument("--mode", choices=["dry-run", "enforce"], default=os.environ.get("MODE", "dry-run"))
    ap.add_argument("--idle-minutes", type=int, default=int(os.environ.get("IDLE_MINUTES", "120")))
    ap.add_argument("--util-threshold", type=int, default=int(os.environ.get("UTIL_THRESHOLD", "5")),
                    help="GPU utilization (%%) at or above which the GPU counts as busy (default 5)")
    ap.add_argument("--min-mem-mib", type=int, default=int(os.environ.get("MIN_MEM_MIB", "1024")))
    ap.add_argument("--interval", type=int, default=int(os.environ.get("INTERVAL", "10")), help="seconds")
    ap.add_argument("--exclude-gpus", default=os.environ.get("EXCLUDE_GPUS", ""), help="GPU indexes, e.g. 0,2")
    ap.add_argument("--exclude-containers", default=os.environ.get("EXCLUDE_CONTAINERS", ""))
    a = ap.parse_args()
    if a.command == "status":
        cmd_status()
        return
    if os.geteuid() != 0:
        sys.exit("Error: must run as root")
    a.exclude_gpus = csv_list(a.exclude_gpus, int)
    a.exclude_containers = csv_list(a.exclude_containers)
    log(f"Start: mode {a.mode}, idle {a.idle_minutes} min below {a.util_threshold} %, processes >= "
        f"{a.min_mem_mib} MiB, every {a.interval} s, excluded GPUs {a.exclude_gpus or '-'}, "
        f"excluded containers {a.exclude_containers or '-'}")
    r = Reaper(a)
    while True:
        try:
            r.tick()
        except Exception as e:  # a monitoring loop must survive one bad sample
            log(f"ERROR {type(e).__name__}: {e}")
        time.sleep(a.interval)


if __name__ == "__main__":
    main()
