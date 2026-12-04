---
name: cad-model
description: Build, edit, export, visually inspect, and print-check SolidWorks parts using cad-daddy's self-verifying swkit.py and sheet.py helpers. Load before writing any SolidWorks modelling or export script.
---

# Skill: cad-model

Build SolidWorks parts in Python using `solidworks/swkit.py` and verify geometry/visuals with `solidworks/sheet.py`.

## Core Workflow

1. **Hand math first.** Compute expected volume (`expect_dv`), bounding box, and mating dimensions before writing the script.
2. **Model in assembly/robot coordinates (mm, degrees).** Put named constants + their source at the top of the script.
3. **One script = one job = one isolated instance:**
   ```python
   from swkit import *

   with job() as j:
       d = new_part(j.sw, r"...\_wip\<topic>\part.SLDPRT")
       with Sk(d, plane(d, 'Z', 5.0, 'BODY_P'), 'BODY') as s:
           s.rect((0, 0, 5.0), (60, 30, 5.0))
       extrude(d, s.feat, 'BODY', 10.0, mode=MID, expect_dv=60 * 30 * 10)
       save(d)
       export(j.sw, d, r"...\_wip\<topic>\part.stl")
       export(j.sw, d, r"...\_wip\<topic>\part.step")
   ```
4. **Never use `GetActiveObject` or `Dispatch("SldWorks.Application")`.** Always use `job()` or `session(state_file)`.
5. **Pick geometry by coordinates/normals/radii (`pick`, `side`, `edges_of`, `edges_along`, `edges_where`), never by face/edge names or indices.** Always assert `len(picked)` matches expectations.
6. **Check every feature's logged state:** verify `volume_mm3`, `box`, `bodies == 1`, and `feature_errors(d) == []`.

## Critical Traps & Cures

- **Mid-plane over blind:** Use `mode=MID` whenever symmetric; for `BLIND`, pass `want=(axis_idx, sign, plane_coord)` so `extrude()` verifies direction.
- **No near-coincident faces:** Overshoot cuts by 0.1–0.5 mm into empty space; thin slivers break meshing later.
- **Revolve rounds as true arcs (`s.arc`), not polylines:** Polyline rounds create facet slivers that block fillets on intersecting lofts.
- **Loft twist check (mandatory for >2 sections):** Run `sheet.loft_twist(tris, stations, axis=...)` or `python solidworks/sheet.py part.stl --twist z:...`. If any stretch twists >20 deg, pass explicit `loft(..., at=[same_corner_per_section])`.
- **Blending lofts into flat faces:** If `fillet()` fails on the seam, use `skirt(d, outline, axis, at, radius, name)`.
- **Editing saved parts:** Call `save_as()` first when writing a variant; prefer `set_dim()` / `redraw_circles()` over rebuilding from scratch when editing an existing part.

## Mandatory Done Checks

- Re-measure every spec dimension on the finished solid (`pick` + `face_info`, not just total volume).
- Generate and **visually inspect** the 8-view picture sheet: `python solidworks/sheet.py part.stl`.
- Run clearance ray-checks with `sheet.inside(tris, pts)` on bores, slots, and cable tunnels.
- For printed parts, run `python solidworks/sheet.py part.stl --printable +z` (and compare candidate orientations in a table of height, outward-face overhang area, and layer strength).

Full reference: `playbook/03-modelling.md`, `playbook/04-export.md`, `solidworks/selftest.py`.
