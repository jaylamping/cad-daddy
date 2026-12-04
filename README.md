# cad-daddy

Everything a model needs to do scripted SolidWorks work and get it right: fail-fast Python helpers that refuse to carry
on after a silent failure, a local Parallels VM lifecycle helper (`joey-vm`), task-scoped Agent Skills, a playbook of
hard-won CAD/FEA lessons, and a benchmark with checkable answers.

It is written for any model, large or small, cloud or local: the helpers are plain Python, the skills and playbook are
plain Markdown, and the benchmark grades results, not style.

## Layout

| Folder / File | What it holds |
| --- | --- |
| [cad_daddy.toml](cad_daddy.toml) | Machine, `joey-vm` RAM/CPU profiles, lock/claims paths, printer limits, and material presets (`PETG`, `STEEL`, `BRASS`, `AL6061`, `PA_CF`) |
| [solidworks/](solidworks/) | `swkit.py` (modelling), `swfea.py` (static + contact studies, `judge()`), `sheet.py` (8-view picture sheets, `inside()`, `loft_twist()`, `printability()`), `sw_instance.py` (per-job isolated instances + keeper), `sw_kill.py` (safe cleanup), `selftest.py` (194 checks against hand answers), [RULES.md](solidworks/RULES.md) |
| [pc/](pc/) | `cli.py` (unified `cad` CLI + `cad contract --json`), `backends.py` (Parallels / Local / HTTP pluggable backends), `jobs.py` + `job_runner.py` (detached guest runner with auto-lease heartbeat + `events.jsonl`), `server.py` (bearer-authed `/v1` HTTP bridge), `tunnel.py` (optional Tailscale Serve helper), `vm.py` (tokenized VM leases & host/oMLX RAM budget), `config.py`, `keepawake.py` + `keepawake_mac.sh`, `capped.py`, `claims.py`, `sw_watch.py`, `run_metrics.py`, `metrics_table.py` |
| [skills/](skills/) | Compact, task-scoped Agent Skills (`cad-vm`, `cad-model`, `cad-fea`, `cad-review`) for Claude Code, Codex, Antigravity, OpenCode, and Pi |
| [playbook/](playbook/README.md) | Detailed reference pages (session, COM, modelling, export, FEA, judgment, done, workflow) and [EVAL.md](playbook/EVAL.md) |
| [eval/](eval/) | Four task sets (routine, depth, design sense, stress) and graded multi-model runs |

## Start here (`cad` CLI + `joey-vm` on macOS)

Install `cad` onto `PATH` (editable):

```bash
uv tool install --editable .
cad contract --json   # complete machine-readable CLI, exit-code, env-var, and HTTP /v1 contract
```

1. Check backend, VM + host/oMLX RAM budget, and acquire a **mandatory** tokenized VM lease:
   ```bash
   cad doctor --json
   cad vm start --profile model \
     --lease my-session --thread-id <thread-id> --harness t3-code --task "selftest"
   # Capture the printed owner_token:
   export CAD_VM_LEASE=my-session CAD_VM_LEASE_TOKEN=<owner_token>
   ```
2. Run a detached SolidWorks job inside `joey-vm` (auto-beats lease, survives harness timeouts, logs to `~/.cad-daddy/logs/events.jsonl`):
   ```bash
   cad job submit --script solidworks/selftest.py --request-id st-model --wait -- model
   cad job logs <job_id>
   cad vm lease release my-session
   ```
3. Optional remote/frontend-agnostic access (`cad serve` + optional Tailscale HTTPS):
   ```bash
   cad serve --port 8443           # bearer-authenticated /v1 HTTP API on 127.0.0.1:8443
   cad tunnel up --port 8443       # optional Tailscale Serve HTTPS exposure (or use cloudflared/SSH)
   ```
4. For agents: run `cad contract --json`, load the relevant skill under [skills/](skills/) (`cad-vm`, `cad-model`, `cad-fea`, `cad-review`), and consult [playbook/README.md](playbook/README.md) for deep dives.
5. To benchmark another model: [playbook/EVAL.md](playbook/EVAL.md#running-it-on-another-model).

## Repository Boundaries & Integration (3-Repo Architecture)

This repository is one of **three intentionally separate repositories**. Keep every change in the repo that owns it:

| Repo | Owns | Does NOT own | Language / Toolchain |
| --- | --- | --- | --- |
| **`cad-daddy`** *(this repo)* | Env-agnostic SolidWorks COM/FEA execution engine (`solidworks/`), VM lifecycle & lease authority (`pc/vm.py`), detached job runner, Agent Skills (`skills/`), playbook (`playbook/`), and model benchmarks (`eval/`). | Robot part designs, product acceptance gates, or browser/phone 3D UI. | Python + pywin32 (Windows/VM) + macOS Parallels CLI |
| **`roark`** | Humanoid robot product: Rust firmware/control, electronics, `cad/` designs of record (`.SLDPRT`, `.step`, `.stl` via Git LFS, `cad/scripts/`), product acceptance gates (`tools/cad/`), print logs, and TandemCAD defect pin files committed alongside parts. Pins a specific `cad-daddy` SHA. | Copies of `swkit`/`swfea`/`sw_instance`, model eval corpora, or web viewer builds. | Rust + product CAD scripts (calls `cad-daddy` CLI/libs) |
| **`tandemcad`** | Browser/phone/Tauri 3D model viewer + small HTTP server over Tailscale HTTPS for tapping physical print defects in 3D model-frame coordinates `(part, sha256, anchor.p, anchor.n, severity, text, fix)` and exporting versioned JSON pin files. | SolidWorks COM automation, FEA solving, VM management, or robot product source. | TypeScript / React / Three.js (+ Tauri) |

**Why three repos:** `cad-daddy` has a 42 MB+ eval corpus and Windows COM tests; `roark` has Rust firmware CI and product release cadences; `tandemcad` has a JS/Three.js/Tauri toolchain. Keeping them separate avoids coupling product PRs to SolidWorks benchmarks or web builds while sharing one clean contract:

- **Interface:** CLI + Agent Skills (`cad-daddy` exposes versioned JSON + stable exit codes; NOT an MCP server as primary interface).
- **Source of truth:** Files + Git LFS (`swkit.export()` writes mm in model frame with `swSTLDontTranslateToPositive`, so STL/STEP coordinates match TandemCAD pins 1:1; never pin a slicer-reoriented 3MF).
- **Integration flow:** `roark` scripts build/export/verify parts using `cad-daddy` -> Joey inspects physical prints in `tandemcad` -> `tandemcad` writes SHA-256-keyed model-frame pins into `roark` -> agents fix the `roark` CAD script via `cad-daddy` and re-verify.

## Remote Windows fallback (`Joey-PC` / `holly-pc`)

When away from the MacBook, run directly on a Windows workstation with SolidWorks + Simulation installed:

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
