---
name: cad-fea
description: Set up, run, converge, and judge SolidWorks Simulation static and contact FEA studies using cad-daddy's swfea.py. Load before writing or interpreting any SolidWorks FEA script.
---

# Skill: cad-fea

Run linear static and contact FEA in SolidWorks Simulation via `solidworks/swfea.py` and render verdicts exclusively through `swfea.judge()`.

## Predict Before Running

Log three predictions before every solve: expected node count (~`12 * vol_mm3 / el_mm^3`), hand displacement, and expected peak stress + location. If node count is >2x off, displacement >3x off, or the peak sits on an unexpected feature: **stop and debug setup before reading stresses**.

## Standard Study Order

Load Simulation **before** opening the document, rebuild before picking faces, check every `pick()` count, then call `static()`:

```python
from swkit import *
from swfea import *

with job() as j:
    j.simulation()
    d = open_doc(j.sw, part_path)
    d.ForceRebuild3(False)
    fix = pick(d, kind='plane', normal=(-1, 0, 0))
    load_f = pick(d, kind='plane', normal=(1, 0, 0))
    assert len(fix) == 1 and len(load_f) == 1
    r = static(j, d, 'CASE_1', PETG,
               fixtures=[('fixed', fix)],
               loads=[('normal', load_f, 100.0)],
               el=2.0)
    print(r.summary())
```

Materials available from `cad_daddy.toml`: `PETG`, `STEEL`, `BRASS`, `AL6061`, `PA_CF`.

## Mandatory Study Gates

1. **Five checks with numbers:** reaction vs applied load, displacement vs hand estimate, peak location, mask exclusions stated with hidden values, and mesh convergence over **3 mesh sizes** (`converge(..., layers=normal)`).
2. **Never trust a single rigid `'remote'` load beside holes/thin walls:** Run a second load model (e.g., `'bearing'` on a bore, or `'normal'` on actual fastener/pad faces) and report the higher stress.
3. **Second support check:** Whenever fixing a screw-hole wall creates a climbing singularity, also test a washer/head-ring support or report the plateau distance (1, 2, 3, 5 mm).
4. **All 3 PETG failure measures across candidate print orientations:** von Mises (45 MPa), across-layer tension (22.5 MPa), interlayer shear (13 MPa) via `layer_stress` and `layer_shear`.
5. **Contact studies:** Prove the contact is active (not accidentally bonded) with a tiny-load proof run, sum contact force vs applied load, and never pass on a growing contact-edge peak without rounding the contacting corner (or reporting 1 mm inboard beside the peak).
6. **Verdict from `swfea.judge()` only:** Never invent `"pass"` / `"fail"` in prose. A rising measure with growing steps is a singularity (`not shown`), never a pass.

## Operational Guardrails

- Respect `HEAVY_NODES` (200k) and `MAX_NODES` (450k) — `static()` acquires `heavy_solve_lock` automatically above `HEAVY_NODES`.
- If a mesh exceeds `MAX_NODES`, coarsen global `el` with tighter local `ctrl`, apply symmetry, or isolate the governing body—do not abandon the task.
- Record `stamp(folder, label)` timings and keep `runs.log` with the results.

Full reference: `playbook/05-fea.md`, `playbook/06-judgment.md`, `playbook/07-done.md`.
