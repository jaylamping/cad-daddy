---
name: cad-vm
description: Start, size, inspect, acquire mandatory VM leases for, execute commands in, and safely stop the local Parallels Windows SolidWorks VM (joey-vm) from macOS without overcommitting host RAM or shutting down the VM under another agent.
---

# Skill: cad-vm

Drive `joey-vm` (Parallels Windows 11 on macOS) cleanly via `pc/vm.py`.

## MANDATORY: VM Lease Protocol (Not Optional)

**Every model/agent that touches `joey-vm` MUST acquire and maintain an active lease** in the shared lease folder
(`~/.cad-daddy/vm-leases/` on macOS = `Z:\.cad-daddy\vm-leases\` inside `joey-vm`).

- `pc/vm.py exec` and `pc/vm.py selftest` **refuse to run** without `--lease <id>` (or `CAD_VM_LEASE=<id>`), and automatically refresh your lease heartbeat on every command.
- Your lease **must** record your originating `--thread-id` (T3 Code thread ID or harness session ID) and `--harness` so any other agent needing to stop or resize `joey-vm` can directly confirm whether your thread is still active (e.g., via `t3_thread_read`).
- During long non-`exec` pauses while you still need the VM, refresh with `pc/vm.py lease beat <id>` before the 15-minute TTL expires.
- Always run `pc/vm.py lease release <id>` (or `pc/vm.py stop --release-lease <id>`) as soon as you finish with `joey-vm`.

## Standard Lifecycle Commands

```bash
# 1. Inspect VM state, RAM budget (vs oMLX), active leases, and SolidWorks processes
python3 pc/vm.py status

# 2. Acquire lease + size & start VM in one step
python3 pc/vm.py start --profile model \
  --lease my-task --thread-id <your-t3-thread-id> --harness t3-code --model <model> --task "what you are doing"

#    Profiles: slice (16G/8c), model (24G/12c), fea (48G/16c), heavy (60G/16c)
#    Or acquire separately (works from BOTH macOS and inside joey-vm):
python3 pc/vm.py lease acquire my-task --thread-id <your-t3-thread-id> --harness t3-code --task "..."

# 3. Run commands inside joey-vm (auto-refreshes lease heartbeat)
python3 pc/vm.py exec --lease my-task -- powershell.exe -NoProfile -Command "python Z:\code\cad-daddy\solidworks\sw_instance.py --status"
python3 pc/vm.py selftest --lease my-task

# 4. Refresh manually if waiting on something long
python3 pc/vm.py lease beat my-task --task "step 3 of 5"

# 5. Release your lease when done (or stop VM cleanly if nobody else holds a lease)
python3 pc/vm.py lease release my-task
python3 pc/vm.py stop --release-lease my-task
```

## Before Stopping or Resizing `joey-vm`

1. Run `python3 pc/vm.py lease list` (or `status`).
2. **`pc/vm.py stop` automatically refuses** if any other active lease OR any `SLDWORKS.exe`/`cwanalysisproc.exe`/`star.exe` process exists, printing each holder's `harness`, `thread_id`, and `task`.
3. If another agent holds a live lease, **check its `thread_id` directly** (e.g., `t3_thread_read(threadId)`) to verify whether it is actually still working before waiting or pruning stale leases (`pc/vm.py lease prune`). Never `--force` stop over a live session.

## Operational Guardrails

- **Host RAM budget:** `pc/vm.py start` enforces `VM RAM + oMLX pool RAM + 16 GiB reserve <= host RAM`. If you need `--profile fea` (48 GiB) while multiple local models are loaded in oMLX, unload an unused oMLX model first.
- **Never run a SolidWorks job under a bare `timeout`.** Killing Python mid-COM call leaves `SLDWORKS.exe` half-closed.
- **Keep Mac awake during solves:** verify `zsh pc/keepawake_mac.sh status` on macOS and `python pc/keepawake.py status` inside `joey-vm`.
- **Shared workspace:** macOS `/Users/joseph/code/...` maps to `Z:\code\...` (`\\Mac\Home\code\...`) inside `joey-vm`.

Full process-sharing and recovery rules: `solidworks/RULES.md` and `playbook/01-session.md`.
