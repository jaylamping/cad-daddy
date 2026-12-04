---
name: cad-vm
description: Start, size, inspect, acquire mandatory VM leases for, submit detached jobs to, and safely stop a local Parallels Windows CAD VM (or remote `cad serve` endpoint) without overcommitting host RAM or shutting down the VM under another agent.
---

# Skill: cad-vm

Drive a local Parallels Windows CAD VM or a remote `cad serve` endpoint cleanly via the unified `cad` CLI on `PATH` (backed by `pc/cli.py` and `pc/vm.py`).

Run `cad contract --json` at any time for the complete machine-readable CLI, exit-code, env-var, and HTTP `/v1` API specification.

## MANDATORY: VM Lease Protocol (Not Optional)

**Every model/agent that touches a shared CAD VM MUST acquire and maintain an active tokenized lease** in the shared lease folder
(`~/.cad-daddy/vm-leases/` on macOS = `Z:\.cad-daddy\vm-leases\` inside the VM).

- Acquiring a lease returns a unique `owner_token` and monotonic `generation`. Save that token (`export CAD_VM_LEASE=<id> CAD_VM_LEASE_TOKEN=<token>` or pass `--lease <id> --token <token>`).
- `cad job submit`, `cad vm exec`, and `cad vm selftest` **refuse to run** without BOTH a live lease ID and matching `owner_token`.
- **Prefer `cad job submit` + `cad job wait` for CAD/FEA scripts:** the detached guest runner keeps your VM lease alive automatically during 30-60 minute solves, puts active scratch on local `C:\Temp\cad-daddy\jobs\`, survives harness timeouts, and logs structured telemetry to `~/.cad-daddy/logs/events.jsonl`.
- `acquire` refuses to overwrite another active lease without its token; `beat` refuses to revive an expired/stale lease (re-acquire a new generation instead); `release` and `stop --release-lease` require the matching token unless `--force`.
- Your lease **must** record your originating `--thread-id` (thread or session ID) and `--harness` so any other agent needing to stop or resize the VM can directly confirm whether your thread is still active.
- Always run `cad vm lease release <id>` (or `cad vm stop --release-lease <id>`) as soon as you finish with the VM.

## Standard Lifecycle Commands

```bash
# 1. Inspect backend, VM state, RAM budget (vs oMLX), SolidWorks, leases, and tunnel
cad doctor --json

# 2. Acquire lease + size & start VM in one step (prints token=...; capture it!)
cad vm start --profile model \
  --lease my-task --thread-id <your-t3-thread-id> --harness t3-code --model <model> --task "what you are doing"

#    Default profiles: slice (8G/4c), model (16G/8c), fea (32G/12c), heavy (48G/16c)
#    (customize per machine in ~/.cad-daddy.toml)
#    Or acquire separately (works from host, inside VM, or remotely when CAD_ENDPOINT is set):
cad vm lease acquire my-task --thread-id <your-t3-thread-id> --harness t3-code --task "..."

export CAD_VM_LEASE=my-task
export CAD_VM_LEASE_TOKEN=<owner_token-from-acquire>

# 3. Submit a detached SolidWorks/Python job (idempotent via --request-id; auto-beats lease while running)
cad job submit --script solidworks/selftest.py --request-id selftest-model-1 --wait -- model
cad job status <job_id> --json
cad job logs <job_id> --tail 100
cad job cancel <job_id>

#    Or quick synchronous diagnostic commands:
cad vm exec -- powershell.exe -NoProfile -Command "python Z:\code\cad-daddy\solidworks\sw_instance.py --status"
cad vm selftest

# 4. Optional frontend-agnostic HTTP bridge + Tailscale HTTPS tunnel
cad serve --port 8443
cad tunnel status   # or: cad tunnel up --port 8443 / cad tunnel down
#    Remote clients: CAD_ENDPOINT=https://<node>.ts.net CAD_API_TOKEN=... cad doctor --json

# 5. Release your lease when done (or stop VM cleanly if nobody else holds a lease)
cad vm lease release my-task
cad vm stop --release-lease my-task
```

## Before Stopping or Resizing the VM

1. Run `cad vm lease list` (or `cad doctor`).
2. **`cad vm stop` enters a draining barrier** (blocking new leases during shutdown) and **automatically refuses** if any other active lease exists, any `SLDWORKS.exe`/`cwanalysisproc.exe`/`star.exe` process exists, OR the guest cannot be probed (fail-closed on `UNKNOWN` state).
3. `cad vm start --profile <larger>` refuses if the VM is already running with less RAM than requested (stop cleanly first to resize).
4. If another agent holds a live lease, **check its `thread_id` directly** to verify whether it is actually still working before waiting or pruning stale leases (`cad vm lease prune`). Never `--force` stop over a live session.

## Operational Guardrails

- **Host RAM budget:** `cad vm start` enforces `VM RAM + optional local LLM pool + host reserve <= host RAM` (configured via `~/.cad-daddy.toml`).
- **Never run a SolidWorks job under a bare `timeout`.** Killing Python mid-COM call leaves `SLDWORKS.exe` half-closed.
- **Keep host awake during solves:** verify `zsh pc/keepawake_mac.sh status` on macOS and `python pc/keepawake.py status` inside the VM.
- **Shared workspace:** macOS `$HOME/...` maps to `Z:\...` (`\\Mac\Home\...`) inside Parallels.

Full process-sharing and recovery rules: `solidworks/RULES.md` and `playbook/01-session.md`.
