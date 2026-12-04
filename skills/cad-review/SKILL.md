---
name: cad-review
description: Independently review a scripted CAD build or SolidWorks FEA run from its saved files, logs, picture sheets, and results.json without blindly trusting the builder's prose summary.
---

# Skill: cad-review

Use this protocol for Gate 2 / Gate 3 reviews (typically a frontier model reviewing a fast/local executor's build or FEA run, per `playbook/08-workflow.md`).

## Core Principle

**The builder's report is a claim, not evidence.** Verify every headline number from the raw scripts, `runs.log`, `times.log`, `results.json`, and `sheet.py` picture sheets.

## Checklist

1. **Geometry & Spec Audit**
   - Re-derive hand volumes from the task specification and compare against logged `volume_mm3` and `bbox`.
   - Confirm mating interfaces (bolt circles, bore diameters, clearances) were kept intact—if a contradiction existed, verify the builder moved a free dimension rather than a mating interface.
   - Open the `sheet.py` PNGs and inspect visually: check for pinched/twisted lofts, unblended sharp junctions in load paths, floating bodies, or missing screw access/assembly clearance.
   - For lofts (>2 sections), verify `loft_twist()` was run and every stretch is <20 deg.

2. **FEA & Verdict Audit**
   - Verify `results.json` verdict matches `swfea.judge()` on **all** bodies, load cases, and all three measures (von Mises, layer tension, interlayer shear)—check that the lowest factor in the table is the headline factor.
   - Check `runs.log` and study logs: did reactions match applied loads? Were fixture/load bounding boxes in the right place? Were any solver dialogs logged?
   - Check load & support realism: did a rigid `'remote'` load artificially stiffen a thin wall or hole rim? Did a default 2-element mask hide a real feature peak?
   - Check convergence series: flag any measure with a growing step as a singularity (`not shown`), never `"pass"`.

3. **Manufacturability & Unasked Failure Modes**
   - Verify the print-direction table balances height (`<= bed_mm`), outward-face overhang area (`overhang_mm2`), and layer strength.
   - Check what the study left out: screw preload, thin-strut buckling, actuator heat soak / PETG creep, or dynamic/resonance margins.

4. **Actionable Follow-Up**
   - If fixes are corrections (radius, thickness, missing convergence step, wrong load face), emit numbered, step-by-step instructions with expected hand numbers for the builder.
   - If you are writing a 4th round of tweaks or the load path itself is broken, escalate back to a **planner/redesign** pass rather than nudging dimensions.

## TandemCAD 3D Physical-Print Pin Loop (`cad review`)

When a human leaves 3D defect pins in TandemCAD (stored in `<workspace>/.tandemcad/reviews/<model-path>.json`, Schema 2, in model-frame mm), drive the loop via `cad review`:

```bash
# 1. List open pins and check whether each pin's rev SHA matches the current model on disk
cad review list --workspace /path/to/product-repo --status open --json

# 2. Claim a pin before modifying the CAD script
cad review claim cad/exports/arm/bracket.stl <comment_id> --by <agent-id> --workspace /path/to/product-repo

# 3. Fix the CAD script (using anchor.p / anchor.n in model-frame mm), run via `cad job submit`, re-export STL/STEP

# 4. Propose the fix (automatically hashes the updated STL/STEP and stamps proposal.rev)
cad review propose cad/exports/arm/bracket.stl <comment_id> --by <agent-id> --note "Thickened boss by 1.5 mm" --workspace /path/to/product-repo
```

- **Never set `fixed` or `wontfix`:** only the human reviewer closes pins in TandemCAD after inspecting the updated model or physical print.
- **Coordinate frame rule:** `anchor.p` and `anchor.n` are in **part-local mm**—exact 1:1 for single-part `swkit.export()` STL/STEP files (`swSTLDontTranslateToPositive`), and requiring the named instance transform from `part` when interpreting pins on a multi-part STEP assembly. Never trust coordinates pinned on a slicer-reoriented 3MF plate file.
