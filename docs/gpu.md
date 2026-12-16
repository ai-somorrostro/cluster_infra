# GPUs in the cluster

NVIDIA compute GPUs (RTX A6000 48 GB, A800 40 GB) passed through to VMs with **PCIe passthrough**.

## Full workflow

| Step | Where | Script |
|---|---|---|
| 1. Prepare the node (once per node) | Node | `host/pve_gpu_passthrough.sh --model a6000\|a800 --node <node>`, then reboot the node |
| 2. Assign the GPU to the VM | Proxmox UI | VM → Hardware → Add → PCI Device (*All Functions* if the GPU has audio, like the A6000). Machine `q35` **without vIOMMU** (see below) |
| 3. Drivers in the VM | Inside the VM | `sudo guest/install_nvidia_drivers.sh`, then reboot the VM |
| 4. Limit VRAM (optional, shared VMs) | Node or your machine | `vm/vm_install_vram_killer.sh --limit <MiB> <vmid>` |
| 5. Free idle GPUs (optional, LXD labs) | Node or your machine | `vm/vm_install_gpu_idle_reaper.sh <vmid>` |

> [!WARNING]
> **No vIOMMU in GPU VMs** (`machine: q35`, not `q35,viommu=intel|virtio`). With a vIOMMU every DMA page the
> guest driver maps becomes a VFIO mapping on the node, and several CUDA processes per GPU exhaust them
> (`vfio_container_dma_map(...) = -28 (No space left on device)` in the node syslog). The GPUs then compute
> garbage without any CUDA error (tensors full of zeros), or fail with `Xid 13 Illegal Instruction Encoding`,
> and finally `nvidia_uvm` hangs. One process per GPU works, so it only shows up under load. Found on VM 106
> with MIG on 2026-11-05; fix: `qm set <vmid> --machine q35`, then stop/start the VM.

## 1. Node: `host/pve_gpu_passthrough.sh`

What it does on the node:

- **IOMMU:** adds `amd_iommu=on iommu=pt` to `/etc/kernel/cmdline` (proxmox-boot-tool) or GRUB, unless already there.
- **VFIO:** adds `vfio`, `vfio_iommu_type1` and `vfio_pci` to `/etc/modules`.
- **GPU IDs:** writes `/etc/modprobe.d/vfio-pci-<model>.conf` with `options vfio-pci ids=<GPU>[,<audio>]`. The IDs are detected from `lspci -nn`, including the `.1` function of the same slot.
- **KVM:** `/etc/modprobe.d/kvm.conf` with `ignore_msrs=1`.
- **Host drivers:** `/etc/modprobe.d/blacklist-nvidia-host.conf` (nouveau and nvidia*).
- **initramfs:** `update-initramfs -u -k all`.

Every file it modifies keeps a `.bak` backup. Options:

- `-n` shows the changes without applying them.
- `--node` copies the script to the node over ssh and runs it there (needs ssh as root).
- `--reboot` reboots the node at the end.

After the reboot, `lspci -nnk | grep -A3 'RTX A6000'` must show `Kernel driver in use: vfio-pci`.

> If a node has **two different models**, each `--model` writes its own `vfio-pci-<model>.conf`. Check that the final `ids=` contains every ID (the last `options vfio-pci` line wins).

## 3. VM: `guest/install_nvidia_drivers.sh`

Installs:

- the driver recommended by `ubuntu-drivers` (or `--driver nvidia-driver-XXX`);
- `nvidia-cuda-toolkit`;
- NVIDIA Container Toolkit, configuring Docker if it is installed;
- `nvtop`.

To skip parts: `--no-cuda` and `--no-container-toolkit`.

Check after the reboot:

```bash
nvidia-smi
docker run --rm --gpus all nvidia/cuda:12.4.1-base-ubuntu22.04 nvidia-smi
```

## 4. VRAM limit: vram-killer

For VMs whose GPU is shared by several users. The `vram-killer` service:

1. every interval (5 s by default) adds up the VRAM of every process using the GPU (`nvidia-smi --query-compute-apps`);
2. if the total goes over the limit, it `SIGKILL`s the process that **started last**.

Everything is logged to `/var/log/vram_killer.log`.

```bash
vm/vm_install_vram_killer.sh --limit 8192 121                  # 8 GiB
vm/vm_install_vram_killer.sh --limit 20480 --interval 2000 105 106
vm/vm_install_vram_killer.sh 105:20480 109:40960               # per-VM limit
vm/vm_install_vram_killer.sh --uninstall 121
```

Inside the VM:

```bash
systemctl status vram-killer
tail -f /var/log/vram_killer.log
```

To change the limit, just run the script again: it updates the service.

Tested with a fake `nvidia-smi`: with two 5000 MiB processes and an 8192 MiB limit it kills the most recent one and keeps the other.

## 5. Idle GPUs: gpu-idle-reaper

For the LXD lab VMs (one GPU, or one MIG slice, per container). A model left loaded keeps the GPU memory (and 5-15 W) while nobody uses it. The `gpu-idle-reaper` service stops it, whatever the engine (vLLM, Ollama, llama.cpp, a notebook):

1. every 10 s it samples the utilization of each GPU and the processes that hold GPU memory (`nvidia-smi`);
2. a process is idle when its GPU has stayed under 5 % for 120 min, counted from the last busy sample or from when the process was first seen (so a restart of the service never stops anything right away);
3. it looks at the cgroup of the process to choose how to stop it:

| Where the process runs | Action | Why |
|---|---|---|
| Docker container inside the LXD container | `docker stop` | Docker does not restart a container stopped by hand, whatever its restart policy |
| Main process of a systemd service | `systemctl stop` | `Restart=always` would bring it back after a kill |
| Anything else | The whole **job**: `SIGTERM` to its root, `SIGKILL` to what is left after 30 s | Killing only the GPU process can leave a broken server behind (`vllm serve` without its engine keeps its port) |

The job is found without knowing the engine. From the GPU process it goes up the process tree while the parent is in the same process group, and stops before:

- a session leader with a terminal (interactive shell: SSH, tmux, editor terminals) or the main process of a systemd service;
- the container init, or a process that has other sessions below it (an editor server, tmux);
- if the process leads its own session without a terminal (a Jupyter kernel, a `setsid`/`nohup` daemon), it is the root.

So `vllm serve` started from a shell is stopped with its engine, a `nohup` server or a Jupyter kernel alone with their children, and the Ollama runner alone (`ollama serve`, a service, keeps running and loads the model again on the next request).

It never touches host processes, excluded GPUs or containers, processes under 1 GiB, or GPUs in MIG mode (`nvidia-smi` has no per-instance utilization; DCGM is installed for that but the per-instance measurement is not implemented yet). If a new GPU process shows up in the same container within 15 min of an action, it logs a warning.

It starts in **dry-run** mode: it only logs what it would do. Decisions go to the journal (shipped to Loki by Alloy); in enforce mode the container also gets a line in `/var/log/gpu-idle-reaper.log`, shown at login.

```bash
vm/vm_install_gpu_idle_reaper.sh 106 109
vm/vm_install_gpu_idle_reaper.sh --set EXCLUDE_GPUS=0 --set EXCLUDE_CONTAINERS=teacher-demo 105
vm/vm_install_gpu_idle_reaper.sh --set MODE=enforce --set IDLE_MINUTES=180 105 106 109
vm/vm_install_gpu_idle_reaper.sh --uninstall 106
```

Settings live in `/etc/default/gpu-idle-reaper` (`MODE`, `IDLE_MINUTES`, `UTIL_THRESHOLD`, `MIN_MEM_MIB`, `INTERVAL`, `EXCLUDE_GPUS`, `EXCLUDE_CONTAINERS`); settings not given keep their value. Inside the VM:

```bash
gpu_idle_reaper.py status            # idle time per GPU and process, and what is skipped
journalctl -u gpu-idle-reaper -f     # DRY-RUN / ACTION / OK / ERROR lines
```

### DCGM (for MIG)

DCGM measures the activity of each MIG instance (field 1001, `GR_ENGINE_ACTIVE`). It comes from NVIDIA's CUDA repo; pin that repo so that only DCGM can come from it (the repo also ships drivers and the container toolkit, and `cuda-keyring` adds a priority 600 pin for all of it):

```bash
curl -fsSLo /tmp/cuda-keyring.deb https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2404/x86_64/cuda-keyring_1.1-1_all.deb
sudo dpkg -i /tmp/cuda-keyring.deb
sudo tee /etc/apt/preferences.d/00-nvidia-repo-dcgm-only <<'PIN'
Package: datacenter-gpu-manager* dcgmi nv-hostengine libdcgm*
Pin: origin developer.download.nvidia.com
Pin-Priority: 500

Package: *
Pin: origin developer.download.nvidia.com
Pin-Priority: -1
PIN
sudo apt-get update
# cuda13 for driver 580; the proprietary package has the profiling module (fields 1001-1012)
sudo apt-get install --no-install-recommends datacenter-gpu-manager-4-cuda13 datacenter-gpu-manager-4-proprietary
sudo systemctl enable --now nvidia-dcgm
dcgmi dmon -e 1001,203,252 -c 3
```

`--install-recommends` (as in NVIDIA's guide) would also pull OpenMPI and the AMD HIP runtime for the diagnostics; they are not needed. While a DCGM profiling watch is active, Nsight Compute (`ncu`) cannot use the counters of that GPU.

## MIG slices per container

To share A800s between several people with guaranteed memory and compute, see [mig.md](mig.md) (`vm/vm_mig_lxd.sh`).

## YOLO

Docker training environment: [`telecomunicaciones/gpu_utils/yolo-training/`](../telecomunicaciones/gpu_utils/yolo-training/README.md).
