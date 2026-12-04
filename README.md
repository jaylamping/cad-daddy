# cad-daddy

An open, model-agnostic orchestration engine and CAD/FEA toolkit for AI agents: a unified `cad` CLI with detached job
execution, pluggable execution backends (local workstation, Parallels Windows VM, or remote HTTP/Tailscale), STL visual
inspection (`sheet.py`), task-scoped Agent Skills, a battle-tested SolidWorks COM/FEA adapter (`solidworks/`), and a
checkable CAD/FEA benchmark (`eval/`).

It is designed for **any model** (cloud or local, large or small), **any agent harness** (T3 Code, Claude Code, Codex,
Antigravity, OpenCode, Pi), and **extensible CAD kernels** (SolidWorks is the first production adapter; the `cad` CLI,
job runner, HTTP bridge, and STL inspector have zero SolidWorks lock-in).

## Layout

| Folder / File | What it holds |
| --- | --- |
| [cad_daddy.toml](cad_daddy.toml) | Generic defaults for profiles, lock/claims/log paths, backend/server settings, printer limits, and material presets (`PETG`, `STEEL`, `BRASS`, `AL6061`, `PA_CF`). Personal overrides go in `~/.cad-daddy.toml` (see [cad_daddy.example.toml](cad_daddy.example.toml)). |
| [pc/](pc/) | CAD-agnostic orchestration core: `cli.py` (unified `cad` CLI + `cad contract --json`), `backends.py` (`parallels` / `local` / `http`), `jobs.py` + `job_runner.py` (detached runner with auto-lease heartbeat + `events.jsonl`), `server.py` (bearer-authed `/v1` HTTP bridge), `tunnel.py` (optional Tailscale Serve helper), `reviews.py` (TandemCAD Schema 2 `cad review` CLI), `friction.py` + `daily_audit.py` (read-only telemetry & watermark-fenced daily audit), `vm.py` (tokenized VM leases & host RAM budget), `cadjob.py` (pipeline job open/close/metrics), `config.py`, `keepawake.py` + `keepawake_mac.sh`, `capped.py`, `claims.py`, `sw_watch.py`, `run_metrics.py`, `metrics_table.py` |
| [solidworks/](solidworks/) | First production CAD kernel adapter: `swkit.py` (modelling), `swfea.py` (static + contact studies, `judge()`, per-solver `node_limit()`), `sheet.py` (CAD-agnostic 8-view STL picture sheets, `inside()`, `loft_twist()`, `printability()`), `sw_instance.py` (per-job isolated instances + keeper), `sw_kill.py` (safe cleanup), `selftest.py` (194 checks against hand answers), [RULES.md](solidworks/RULES.md) |
| [skills/](skills/) | Compact, task-scoped Agent Skills (`cad-vm`, `cad-model`, `cad-fea`, `cad-review`, `cad-audit`) |
| [skill/](skill/SKILL.md) | Pipeline `cad-daddy` skill entry point for SolidWorks part requests |
| [playbook/](playbook/README.md) | Detailed SolidWorks/FEA engineering reference pages (session, COM, modelling, export, FEA, judgment, pipeline) and [EVAL.md](playbook/EVAL.md) |
| [eval/](eval/) | Four task sets (routine, depth, design sense, stress) and graded multi-model runs |

## Start here

Install `cad` onto `PATH` (editable locally, or directly from GitHub via `uv tool install`):

```bash
uv tool install --editable .
cp cad_daddy.example.toml ~/.cad-daddy.toml   # optional: customize VM name, RAM profiles, or remote endpoint
cad contract --json                           # complete machine-readable CLI, exit-code, env-var, and HTTP /v1 contract
```

1. Check backend, VM/host RAM budget, and acquire a **mandatory** tokenized VM lease (when driving a shared Parallels VM):
   ```bash
   cad doctor --json
   cad vm start --profile model \
     --lease my-session --thread-id <thread-id> --harness t3-code --task "selftest"
   # Capture the printed owner_token:
   export CAD_VM_LEASE=my-session CAD_VM_LEASE_TOKEN=<owner_token>
   ```
2. Run a detached CAD/FEA job (auto-beats lease, survives harness timeouts, logs to `~/.cad-daddy/logs/events.jsonl`):
   ```bash
   cad job submit --script solidworks/selftest.py --request-id st-model --wait -- model
   cad job logs <job_id>
   cad vm lease release my-session
   ```
3. Optional remote/frontend-agnostic access (`cad serve` + optional Tailscale HTTPS or any reverse proxy):
   ```bash
   cad serve --port 8443           # bearer-authenticated /v1 HTTP API on 127.0.0.1:8443
   cad tunnel up --port 8443       # optional Tailscale Serve HTTPS exposure (or use cloudflared/SSH)
   ```
4. For agents: run `cad contract --json`, load the relevant skill under [skills/](skills/) (`cad-vm`, `cad-model`, `cad-fea`, `cad-review`), and consult [playbook/README.md](playbook/README.md) for deep dives.
5. To benchmark another model: [playbook/EVAL.md](playbook/EVAL.md#running-it-on-another-model).

## Contributing

Work on a branch and open a PR. Commits and PR descriptions describe the change only, and nothing in the repo carries AI
or tool attribution: the rule, and the check that enforces it, are in [CLAUDE.md](CLAUDE.md).

## Repository Boundaries & Integration (3-Repo Architecture)

`cad-daddy` is designed to sit cleanly beside a **product repo** (e.g. `roark`) and a **3D visual review app** (e.g. `tandemcad`), each owning one concern:

| Repo | Owns | Does NOT own | Language / Toolchain |
| --- | --- | --- | --- |
| **`cad-daddy`** *(this repo)* | Env-agnostic `cad` CLI, detached job runner, VM lease authority, HTTP `/v1` bridge, CAD kernel adapters (`solidworks/`, extensible to FreeCAD/CadQuery/Fusion), Agent Skills (`skills/`), playbook (`playbook/`), and model benchmarks (`eval/`). | Product part designs, product acceptance gates, or browser/phone 3D UI. | Python + pywin32 (Windows/VM) + macOS Parallels CLI |
| **Product repo** *(e.g. `roark`)* | Product source (firmware/control/electronics), `cad/` designs of record (`.SLDPRT`, `.step`, `.stl` via Git LFS, `cad/scripts/`), product acceptance gates (`tools/cad/`), print logs, and defect pin files committed alongside parts. Pins a specific `cad-daddy` SHA. | Forked copies of `cad-daddy` tools, model eval corpora, or web viewer builds. | Product stack + CAD build scripts (calls `cad` CLI / pinned libs) |
| **3D review viewer** *(e.g. `tandemcad`)* | Browser/phone/Tauri 3D model viewer + small HTTPS server for tapping physical print defects in 3D model-frame coordinates `(part, sha256, anchor.p, anchor.n, severity, text, fix)` and exporting versioned JSON pin files. | CAD kernel automation, FEA solving, VM management, or product source. | TypeScript / React / Three.js (+ Tauri) |

**Why keep them separate:** `cad-daddy` carries benchmarks and Windows CAD automation; product repos have their own CI/release cadences; a 3D viewer has a JS/Three.js/Tauri toolchain. They integrate through one versioned contract:

- **Interface:** CLI + Agent Skills (`cad contract --json`, versioned JSON envelopes, stable exit codes, optional `/v1` HTTP bridge).
- **Source of truth:** Files + Git LFS (`swkit.export()` writes mm in model frame with `swSTLDontTranslateToPositive`, so STL/STEP coordinates match 3D review pins 1:1; never pin a slicer-reoriented 3MF).
- **Integration flow:** Product scripts build/export/verify parts via `cad-daddy` -> human inspects physical prints in the 3D viewer -> viewer writes SHA-256-keyed model-frame pins into the product repo -> agents fix the CAD script via `cad-daddy` and re-verify.

## Self-Improving Telemetry & Daily Impartial Audit

Every detached job appends structured telemetry to `~/.cad-daddy/logs/events.jsonl` and every VM lease transition writes to `~/.cad-daddy/vm-leases/lease-history.jsonl`. Both are readable directly on macOS with **zero VM wakeups**:

```bash
cad friction --since-hours 24 --json       # Failures, lost/orphaned jobs, stalls, p50 regressions, lease contention
cad audit --dry-run --json                 # Incremental watermark-fenced audit (no watermark advance)
cad audit --json --write-brief brief.md    # Advance watermark and emit sanitized PR brief when actionable
```

To run a daily impartial audit automatically without waking the CAD VM:
- **Via agent scheduler (e.g. T3 `/schedule`):** Schedule daily at `07:30` following [skills/cad-audit/SKILL.md](skills/cad-audit/SKILL.md) — runs one atomic `cad audit --json --write-brief ~/.cad-daddy/logs/latest-audit.md`, exits silently when `actionable` is `false`, and opens a **draft PR** (never auto-merged) only when real regressions or recurring faults accumulate.
- **Via macOS `launchd` / `cron`:** Run `cad audit --fail-on-findings --write-brief ~/.cad-daddy/logs/latest-audit.md --json` and trigger notifications or an agent run ONLY on exit code `6` (with `ok == true`, `actionable == true`, and `brief_written` set; exit `1` indicates an operational error).

## Native Windows Workstation Usage

On a native Windows machine with SolidWorks + Simulation installed (no Parallels VM needed):

```powershell
pip install -e ".[windows]"
python solidworks/selftest.py
```

Override machine-specific limits or paths via `~/.cad-daddy.toml` or environment variables (`CAD_DADDY_CONFIG`,
`CAD_MIN_FREE_GB`, `CAD_HEAVY_NODES`, `CAD_MAX_NODES`, `FEA_SOLVE_LOCK`, `CAD_CLAIMS_DIR`).

## Notes

- [playbook/04-export.md](playbook/04-export.md) still references downstream `roark` promotion checks (`tools/cad/...`)
  for repos that use that layout.
- The grading keys for task sets B–D are kept outside this repository so benchmark runs cannot read them.
