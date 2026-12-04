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
| [pc/](pc/) | `vm.py` (start/size/exec/stop Parallels `joey-vm` with host + oMLX RAM budget checks), `config.py` (TOML + env loader), `keepawake.py` + `keepawake_mac.sh` (keep Mac awake during VM solves), `capped.py` (memory-capped Python), `claims.py`, `sw_watch.py`, `run_metrics.py`, `metrics_table.py` |
| [skills/](skills/) | Compact, task-scoped Agent Skills (`cad-vm`, `cad-model`, `cad-fea`, `cad-review`) for Claude Code, Codex, Antigravity, OpenCode, and Pi |
| [playbook/](playbook/README.md) | Detailed reference pages (session, COM, modelling, export, FEA, judgment, done, workflow) and [EVAL.md](playbook/EVAL.md) |
| [eval/](eval/) | Four task sets (routine, depth, design sense, stress) and graded multi-model runs |

## Start here (`joey-vm` on macOS)

1. Check VM + host/oMLX RAM budget and acquire a **mandatory** VM lease (recording your thread/session ID so other agents know `joey-vm` is in use):
   ```bash
   python3 pc/vm.py status
   python3 pc/vm.py start --profile model \
     --lease my-session --thread-id <thread-id> --harness t3-code --task "selftest"
   ```
2. Run the SolidWorks self-test inside `joey-vm` (must print `PASS`; auto-refreshes your lease):
   ```bash
   python3 pc/vm.py selftest --lease my-session
   python3 pc/vm.py lease release my-session
   ```
3. For agents: load the relevant skill under [skills/](skills/) (`cad-vm`, `cad-model`, `cad-fea`, `cad-review`) and
   consult [playbook/README.md](playbook/README.md) for deep dives.
4. To benchmark another model: [playbook/EVAL.md](playbook/EVAL.md#running-it-on-another-model).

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
