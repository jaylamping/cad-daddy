---
name: cad-vm
description: Start, size, inspect, acquire mandatory VM leases for, execute commands in, and safely stop the local Parallels Windows SolidWorks VM (joey-vm) from macOS without overcommitting host RAM or shutting down the VM under another agent.
---

# Skill: cad-vm

Drive `joey-vm` (Parallels Windows 11 on macOS) cleanly via `pc/vm.py`.

## MANDATORY: VM Lease Protocol (Not Optional)

**Every model/agent that touches `joey-vm` MUST acquire and maintain an active tokenized lease** in the shared lease folder
(`~/.cad-daddy/vm-leases/` on macOS = `Z:\.cad-daddy\vm-leases\` inside `joey-vm`).

- Acquiring a lease returns a unique `owner_token` and monotonic `generation`. Save that token (`export CAD_VM_LEASE=<id> CAD_VM_LEASE_TOKEN=<token>` or pass `--lease <id> --token <token>`).
- `pc/vm.py exec` and `pc/vm.py selftest` **refuse to run** without BOTH a live lease ID and matching `owner_token`, and automatically refresh your lease heartbeat on every command.
- `acquire` refuses to overwrite another active lease without its token; `beat` refuses to revive an expired/stale lease (re-acquire a new generation instead); `release` and `stop --release-lease` require the matching token unless `--force`.
- Your lease **must** record your originating `--thread-id` (T3 Code thread ID or harness session ID) and `--harness` so any other agent needing to stop or resize `joey-vm` can directly confirm whether your thread is still active (e.g., via `t3_thread_read`).
- During long non-`exec` pauses while you still need the VM, refresh with `pc/vm.py lease beat <id> --token <token>` before the 15-minute TTL expires.
- Always run `pc/vm.py lease release <id> --token <token>` (or `pc/vm.py stop --release-lease <id> --token <token>`) as soon as you finish with `joey-vm`.

## Standard Lifecycle Commands

```bash
# 1. Inspect VM state, RAM budget (vs oMLX), active leases, and SolidWorks processes
python3 pc/vm.py status

# 2. Acquire lease + size & start VM in one step (prints token=...; capture it!)
python3 pc/vm.py start --profile model \
  --lease my-task --thread-id <your-t3-thread-id> --harness t3-code --model <model> --task "what you are doing"

#    Profiles: slice (16G/8c), model (24G/12c), fea (48G/16c), heavy (60G/16c)
#    Or acquire separately (works from BOTH macOS and inside joey-vm; prints JSON with owner_token):
python3 pc/vm.py lease acquire my-task --thread-id <your-t3-thread-id> --harness t3-code --task "..."

export CAD_VM_LEASE=my-task
export CAD_VM_LEASE_TOKEN=<owner_token-from-acquire>

# 3. Run commands inside joey-vm (auto-refreshes lease heartbeat)
python3 pc/vm.py exec -- powershell.exe -NoProfile -Command "python Z:\code\cad-daddy\solidworks\sw_instance.py --status"
python3 pc/vm.py selftest

# 4. Refresh manually if waiting on something long
python3 pc/vm.py lease beat my-task --task "step 3 of 5"

# 5. Release your lease when done (or stop VM cleanly if nobody else holds a lease)
python3 pc/vm.py lease release my-task
python3 pc/vm.py stop --release-lease my-task
```

## Before Stopping or Resizing `joey-vm`

1. Run `python3 pc/vm.py lease list` (or `status`).
2. **`pc/vm.py stop` enters a draining barrier** (blocking new leases during shutdown) and **automatically refuses** if any other active lease exists, any `SLDWORKS.exe`/`cwanalysisproc.exe`/`star.exe` process exists, OR the guest cannot be probed (fail-closed on `UNKNOWN` state).
3. `pc/vm.py start --profile <larger>` refuses if the VM is already running with less RAM than requested (stop cleanly first to resize).
4. If another agent holds a live lease, **check its `thread_id` directly** (e.g., `t3_thread_read(threadId)`) to verify whether it is actually still working before waiting or pruning stale leases (`pc/vm.py lease prune`). Never `--force` stop over a live session.

## Operational Guardrails

- **Host RAM budget:** `pc/vm.py start` enforces `VM RAM + oMLX pool RAM + 16 GiB reserve <= host RAM`. If you need `--profile fea` (48 GiB) while multiple local models are loaded in oMLX, unload an unused oMLX model first.
- **Never run a SolidWorks job under a bare `timeout`.** Killing Python mid-COM call leaves `SLDWORKS.exe` half-closed.
- **Keep Mac awake during solves:** verify `zsh pc/keepawake_mac.sh status` on macOS and `python pc/keepawake.py status` inside `joey-vm`.
- **Shared workspace:** macOS `/Users/joseph/code/...` maps to `Z:\code\...` (`\\Mac\Home\code\...`) inside `joey-vm`.

Full process-sharing and recovery rules: `solidworks/RULES.md` and `playbook/01-session.md`.
