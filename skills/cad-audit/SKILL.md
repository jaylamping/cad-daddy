---
name: cad-audit
description: Daily impartial log audit and self-improving flywheel for cad-daddy. Use when reviewing recent CAD/FEA failures, stalls, duration regressions, or lease issues from host logs without waking the CAD VM.
---

# cad-audit — Impartial Daily Log Audit

Inspect host-side telemetry (`~/.cad-daddy/logs/events.jsonl`, job manifests, and `~/.cad-daddy/vm-leases/lease-history.jsonl`) with **zero VM wakeups**.

## Commands

```bash
# Ad-hoc friction summary over the last 24h (read-only)
cad friction --since-hours 24 --json

# Watermark-fenced incremental audit (dry-run first, then advance)
cad audit --dry-run --json
cad audit --json --write-brief /tmp/cad-audit-brief.md
```

## Daily Scheduled Impartial Audit Protocol

Run this from macOS (e.g., T3 `/schedule` or a `launchd` LaunchAgent) on a daily cadence:

1. **Peek first (zero side effects, zero VM wakeups):**
   ```bash
   cad audit --dry-run --json
   ```
2. **Quiet day exit:** If `new_activity` is `false` or `actionable` is `false`, advance the watermark with `cad audit --json` and exit silently — do not open an issue or PR.
3. **Impartial investigation when `actionable: true`:**
   - Inspect only the cited `job_id`s, `events.jsonl` lines, job logs (`cad job logs <job_id>`), `stall_files`, and `cad_daddy_sha`.
   - Separate genuine infrastructure bugs (runner crash, lease race, export corruption, regression) from expected caller errors (user-authored script syntax/geometry bugs).
   - Reproduce infrastructure bugs with a fast local unit test (`pytest -q`). **Do not wake `joey-vm`** unless the bug strictly requires live SolidWorks COM verification.
4. **Draft PR only — never auto-merge:**
   - Open a focused **draft PR** against `cad-daddy` (or file a brief using `cad audit --write-brief`) citing the exact `job_id`s, `events.jsonl` line numbers, and regression test results.
   - Never auto-merge, force-push, or modify unrelated code.
   - Advance the watermark (`cad audit --json`) once the audit is complete so findings are not duplicated on the next run.
