"""Read-only telemetry & friction analyzer for cad-daddy.

Reads canonical host-side logs (~/.cad-daddy/logs/events.jsonl, jobs/*/manifest.json,
~/.cad-daddy/vm-leases/lease-history.jsonl, and optional runs.log files) with ZERO VM
wakeups and ZERO subprocess calls. Safe on both macOS/Linux and Windows. Stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_PC_DIR = Path(__file__).resolve().parent
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))

import sw_watch  # noqa: E402

SCHEMA_VERSION = 1
MAX_JSONL_LINE_BYTES = 256 * 1024
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
DEFAULT_SINCE_HOURS = 24.0
DEFAULT_BASELINE_DAYS = 14.0
MIN_BASELINE_SAMPLES = 3
REGRESSION_RATIO = 1.5
REGRESSION_MIN_DELTA_S = 5.0
ORPHAN_GRACE_S = 120.0
MAX_EVIDENCE_ITEMS = 10


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fingerprint(category: str, key: str) -> str:
    return hashlib.sha256(f"{category}:{key}".encode("utf-8")).hexdigest()[:12]


def _script_label(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return "<unknown>"
    # Handle both Windows and POSIX separators cleanly on any host OS.
    parts = [p for p in re.split(r"[\\/]+", s) if p]
    if not parts:
        return "<unknown>"
    return "/".join(parts[-2:]) if len(parts) >= 2 else parts[-1]


def _safe_regular_file(path: Path, root: Path) -> bool:
    """Return True only if path exists, is a non-symlink regular file, and stays inside canonical root."""
    try:
        root_real = root.resolve()
        if path.is_symlink():
            return False
        # Reject symlinked intermediate components between root and path.
        rel = path.relative_to(root)
        cur = root
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        real = path.resolve()
        if real != root_real and root_real not in real.parents:
            return False
        return real.is_file()
    except (OSError, ValueError):
        return False


def _read_jsonl_records(
    path: Path,
    root: Path,
    *,
    start_offset: int = 0,
) -> tuple[list[tuple[int, dict[str, Any]]], list[int], dict[str, int]]:
    """Read newline-delimited JSON objects safely, tolerating torn/corrupt lines.

    Returns (records_with_1based_line_no, malformed_line_nos, cursor_info).
    """
    records: list[tuple[int, dict[str, Any]]] = []
    malformed: list[int] = []
    cursor = {"inode": 0, "size": 0, "offset": 0, "lines": 0}
    if not _safe_regular_file(path, root):
        return records, malformed, cursor

    try:
        st = path.stat()
    except OSError:
        return records, malformed, cursor

    size = st.st_size
    inode = getattr(st, "st_ino", 0)
    offset = start_offset if 0 <= start_offset <= size else 0

    line_no = 0
    if offset > 0:
        # Count lines before offset for accurate 1-based line citations.
        try:
            with open(path, "rb") as f:
                prefix = f.read(offset)
            line_no = prefix.count(b"\n")
        except OSError:
            offset = 0
            line_no = 0

    final_offset = offset
    try:
        with open(path, "rb") as f:
            if offset > 0:
                f.seek(offset)
            while True:
                raw = f.readline(MAX_JSONL_LINE_BYTES + 1)
                if not raw:
                    break
                if len(raw) > MAX_JSONL_LINE_BYTES:
                    # Skip remainder of oversized line cleanly.
                    line_no += 1
                    malformed.append(line_no)
                    while not raw.endswith(b"\n"):
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        nl = chunk.find(b"\n")
                        if nl != -1:
                            f.seek(f.tell() - (len(chunk) - nl - 1))
                            break
                    final_offset = f.tell()
                    continue
                if not raw.endswith(b"\n"):
                    # Potentially in-flight torn trailing write; parse if valid JSON,
                    # otherwise do not advance cursor past the incomplete tail.
                    text = raw.decode("utf-8", errors="replace").strip()
                    if not text:
                        final_offset = f.tell()
                        break
                    try:
                        obj = json.loads(text)
                    except json.JSONDecodeError:
                        line_no += 1
                        malformed.append(line_no)
                        break
                    line_no += 1
                    final_offset = f.tell()
                    if isinstance(obj, dict):
                        records.append((line_no, obj))
                    else:
                        malformed.append(line_no)
                    break

                line_no += 1
                final_offset = f.tell()
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError:
                    malformed.append(line_no)
                    continue
                if isinstance(obj, dict):
                    records.append((line_no, obj))
                else:
                    malformed.append(line_no)
    except OSError:
        pass

    cursor = {"inode": int(inode), "size": int(size), "offset": int(final_offset), "lines": int(line_no)}
    return records, malformed, cursor


def _read_manifests(logs_dir: Path) -> tuple[list[tuple[Path, dict[str, Any]]], list[str]]:
    """Read all valid jobs/<id>/manifest.json files without mutating anything."""
    jobs_dir = logs_dir / "jobs"
    manifests: list[tuple[Path, dict[str, Any]]] = []
    corrupt: list[str] = []
    if not jobs_dir.exists() or jobs_dir.is_symlink() or not jobs_dir.is_dir():
        return manifests, corrupt
    try:
        entries = sorted(jobs_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return manifests, corrupt
    for entry in entries:
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
            continue
        mf = entry / "manifest.json"
        if not _safe_regular_file(mf, logs_dir):
            continue
        try:
            if mf.stat().st_size > MAX_MANIFEST_BYTES:
                corrupt.append(str(mf))
                continue
            data = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            corrupt.append(str(mf))
            continue
        if isinstance(data, dict):
            manifests.append((mf, data))
        else:
            corrupt.append(str(mf))
    return manifests, corrupt


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return round(xs[0], 3)
    k = (len(xs) - 1) * pct
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return round(xs[lo], 3)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 3)


def _num(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def analyze_friction(
    *,
    logs_dir: Path,
    leases_dir: Path | None = None,
    runs_roots: list[Path] | None = None,
    since_ts: float | None = None,
    until_ts: float | None = None,
    since_hours: float = DEFAULT_SINCE_HOURS,
    baseline_days: float = DEFAULT_BASELINE_DAYS,
    events_start_offset: int = 0,
    leases_start_offset: int = 0,
) -> dict[str, Any]:
    """Analyze cad-daddy logs and lease history over [since_ts, until_ts] (pure read-only)."""
    now = time.time() if until_ts is None else float(until_ts)
    window_start = (now - max(0.0, float(since_hours)) * 3600.0) if since_ts is None else float(since_ts)
    baseline_start = window_start - max(1.0, float(baseline_days)) * 86400.0

    # Read full events.jsonl for baseline + prior-seen fault kinds, and optionally slice new events by byte offset.
    events_path = logs_dir / "events.jsonl"
    all_events, all_malformed, events_cursor = _read_jsonl_records(events_path, logs_dir, start_offset=0)
    if events_start_offset > 0:
        inc_events, inc_malformed, inc_cursor = _read_jsonl_records(
            events_path, logs_dir, start_offset=events_start_offset
        )
        events_cursor = inc_cursor
    else:
        inc_events = []
        inc_malformed = []

    # Determine which event lines belong to the active window:
    # - If byte-offset cursoring is used (incremental audit), include every newly appended event
    #   even if guest/host clock skew made its `ts` slightly older than window_start.
    # - Otherwise include events with window_start <= ts <= now.
    inc_line_nos = {ln for ln, _ in inc_events}
    window_events: list[tuple[int, dict[str, Any]]] = []
    baseline_events: list[tuple[int, dict[str, Any]]] = []
    for ln, rec in all_events:
        ts = _num(rec.get("ts"))
        if events_start_offset > 0 and ln in inc_line_nos:
            window_events.append((ln, rec))
            continue
        if ts is None:
            continue
        if window_start <= ts <= now + 300.0:
            if events_start_offset == 0:
                window_events.append((ln, rec))
        elif baseline_start <= ts < window_start:
            baseline_events.append((ln, rec))

    # Read manifests for orphan detection, stall files, and reconciled status.
    manifests, corrupt_manifests = _read_manifests(logs_dir)

    # Read lease history.
    lease_events_window: list[tuple[int, dict[str, Any]]] = []
    lease_malformed: list[int] = []
    leases_cursor = {"inode": 0, "size": 0, "offset": 0, "lines": 0}
    if leases_dir is not None:
        lh_path = leases_dir / "lease-history.jsonl"
        if leases_start_offset > 0:
            lease_events_window, lease_malformed, leases_cursor = _read_jsonl_records(
                lh_path, leases_dir, start_offset=leases_start_offset
            )
        else:
            all_lh, lease_malformed, leases_cursor = _read_jsonl_records(lh_path, leases_dir, start_offset=0)
            for ln, rec in all_lh:
                ts = _num(rec.get("ts"))
                if ts is not None and window_start <= ts <= now + 300.0:
                    lease_events_window.append((ln, rec))

    # Build baseline duration & previously-seen fault kinds from pre-window history.
    prior_fault_kinds: set[str] = set()
    baseline_durations: dict[str, list[float]] = {}
    for _, rec in baseline_events:
        if rec.get("event") != "job_finished":
            continue
        status = str(rec.get("status") or "")
        err = str(rec.get("error") or "").strip()
        if status in {"failed", "lost"}:
            k = sw_watch.kind(err or f"status={status} exit={rec.get('exit_code')}")
            prior_fault_kinds.add(k)
        elif status == "succeeded":
            dur = _num(rec.get("duration_s"))
            if dur is not None and dur >= 0:
                baseline_durations.setdefault(_script_label(str(rec.get("script") or "")), []).append(dur)

    # Aggregate window job events.
    submitted_by_id: dict[str, tuple[int, dict[str, Any]]] = {}
    started_ids: set[str] = set()
    finished_by_id: dict[str, tuple[int, dict[str, Any]]] = {}
    cancel_requested_ids: set[str] = set()
    window_durations: dict[str, list[float]] = {}
    fault_groups: dict[str, dict[str, Any]] = {}
    stall_evidence: list[dict[str, Any]] = []
    lost_evidence: list[dict[str, Any]] = []
    shas_seen: set[str] = set()

    for ln, rec in window_events:
        sha = str(rec.get("cad_daddy_sha") or "").strip()
        if sha and sha != "unknown":
            shas_seen.add(sha)
        ev = str(rec.get("event") or "")
        jid = str(rec.get("job_id") or "")
        if ev == "job_submitted" and jid:
            submitted_by_id[jid] = (ln, rec)
        elif ev == "job_started" and jid:
            started_ids.add(jid)
        elif ev == "job_cancel_requested" and jid:
            cancel_requested_ids.add(jid)
        elif ev == "job_finished":
            if jid:
                finished_by_id[jid] = (ln, rec)
            status = str(rec.get("status") or "")
            script_lbl = _script_label(str(rec.get("script") or ""))
            dur = _num(rec.get("duration_s"))
            if status == "succeeded" and dur is not None and dur >= 0:
                window_durations.setdefault(script_lbl, []).append(dur)
            elif status == "failed":
                err = str(rec.get("error") or "").strip() or f"exit_code={rec.get('exit_code')}"
                k = sw_watch.kind(err)
                g = fault_groups.setdefault(
                    k,
                    {
                        "kind": k,
                        "is_new": k not in prior_fault_kinds,
                        "count": 0,
                        "example": err[:240],
                        "scripts": [],
                        "evidence": [],
                    },
                )
                g["count"] += 1
                if script_lbl not in g["scripts"] and len(g["scripts"]) < 5:
                    g["scripts"].append(script_lbl)
                if len(g["evidence"]) < MAX_EVIDENCE_ITEMS:
                    g["evidence"].append(
                        {
                            "job_id": jid,
                            "event_line": ln,
                            "script": script_lbl,
                            "exit_code": rec.get("exit_code"),
                            "cad_daddy_sha": sha,
                        }
                    )
            elif status == "lost":
                if len(lost_evidence) < MAX_EVIDENCE_ITEMS:
                    lost_evidence.append(
                        {
                            "job_id": jid,
                            "event_line": ln,
                            "script": script_lbl,
                            "error": str(rec.get("error") or "")[:200],
                            "cad_daddy_sha": sha,
                        }
                    )

            stalls = rec.get("stall_files") or []
            if isinstance(stalls, list) and stalls:
                if len(stall_evidence) < MAX_EVIDENCE_ITEMS:
                    stall_evidence.append(
                        {
                            "job_id": jid,
                            "event_line": ln,
                            "script": script_lbl,
                            "stall_files": [str(s) for s in stalls[:5]],
                            "cad_daddy_sha": sha,
                        }
                    )

    # Also cross-check manifests updated in window (catches launch failures, lost, or stalled jobs even if job_finished wasn't emitted).
    manifest_by_id: dict[str, tuple[Path, dict[str, Any]]] = {}
    recent_manifest_count = 0
    manifest_failed_ids: set[str] = set()
    for mf_path, mf in manifests:
        jid = str(mf.get("job_id") or mf_path.parent.name)
        manifest_by_id[jid] = (mf_path, mf)
        ts_candidates = [_num(mf.get(k)) for k in ("finished_at", "updated_at", "heartbeat_at", "started_at", "created_at")]
        latest_ts = max((t for t in ts_candidates if t is not None), default=None)
        in_window = latest_ts is not None and (
            (latest_ts > window_start if events_start_offset > 0 else latest_ts >= window_start)
            and latest_ts <= now + 300.0
        )
        if in_window:
            recent_manifest_count += 1
            mf_status = str(mf.get("status") or "")
            mf_sha = str(mf.get("cad_daddy_sha") or "").strip()
            if mf_sha and mf_sha != "unknown":
                shas_seen.add(mf_sha)
            if mf_status == "failed" and jid not in finished_by_id:
                manifest_failed_ids.add(jid)
                script_lbl = _script_label(str(mf.get("script") or ""))
                err = str(mf.get("error") or "").strip() or f"exit_code={mf.get('exit_code')}"
                k = sw_watch.kind(err)
                g = fault_groups.setdefault(
                    k,
                    {
                        "kind": k,
                        "is_new": k not in prior_fault_kinds,
                        "count": 0,
                        "example": err[:240],
                        "scripts": [],
                        "evidence": [],
                    },
                )
                g["count"] += 1
                if script_lbl not in g["scripts"] and len(g["scripts"]) < 5:
                    g["scripts"].append(script_lbl)
                if len(g["evidence"]) < MAX_EVIDENCE_ITEMS:
                    g["evidence"].append(
                        {
                            "job_id": jid,
                            "manifest_path": str(mf_path),
                            "script": script_lbl,
                            "exit_code": mf.get("exit_code"),
                            "cad_daddy_sha": mf_sha,
                        }
                    )
            if mf_status == "lost" and jid not in finished_by_id:
                if len(lost_evidence) < MAX_EVIDENCE_ITEMS:
                    lost_evidence.append(
                        {
                            "job_id": jid,
                            "manifest_path": str(mf_path),
                            "script": _script_label(str(mf.get("script") or "")),
                            "error": str(mf.get("error") or "")[:200],
                            "cad_daddy_sha": mf_sha,
                        }
                    )
            stalls = mf.get("stall_files") or []
            if isinstance(stalls, list) and stalls and jid not in finished_by_id:
                if len(stall_evidence) < MAX_EVIDENCE_ITEMS:
                    stall_evidence.append(
                        {
                            "job_id": jid,
                            "manifest_path": str(mf_path),
                            "script": _script_label(str(mf.get("script") or "")),
                            "stall_files": [str(s) for s in stalls[:5]],
                            "cad_daddy_sha": mf_sha,
                        }
                    )

    # Orphaned submissions: job_submitted that crossed ORPHAN_GRACE_S during this window with no start/finish.
    # For incremental audits (events_start_offset > 0), also check submissions from (window_start - ORPHAN_GRACE_S,
    # window_start] that were still within grace during the previous audit and only aged past grace now.
    all_started_or_finished = {
        str(rec.get("job_id") or "")
        for _, rec in all_events
        if rec.get("event") in {"job_started", "job_finished"}
    }
    orphan_candidates: dict[str, tuple[int, dict[str, Any]]] = dict(submitted_by_id)
    if events_start_offset > 0:
        grace_lo = window_start - ORPHAN_GRACE_S
        for ln, rec in all_events:
            if rec.get("event") != "job_submitted":
                continue
            jid = str(rec.get("job_id") or "")
            sub_ts = _num(rec.get("ts"))
            if jid and sub_ts is not None and grace_lo < sub_ts <= window_start:
                orphan_candidates.setdefault(jid, (ln, rec))

    orphaned_evidence: list[dict[str, Any]] = []
    for jid, (ln, rec) in orphan_candidates.items():
        if jid in all_started_or_finished:
            continue
        sub_ts = _num(rec.get("ts")) or 0.0
        if now - sub_ts < ORPHAN_GRACE_S:
            continue
        mf_pair = manifest_by_id.get(jid)
        mf_status = str(mf_pair[1].get("status") or "") if mf_pair else "missing"
        if mf_status in {"queued", "missing"}:
            if len(orphaned_evidence) < MAX_EVIDENCE_ITEMS:
                orphaned_evidence.append(
                    {
                        "job_id": jid,
                        "event_line": ln,
                        "script": _script_label(str(rec.get("script") or "")),
                        "manifest_status": mf_status,
                        "age_s": round(now - sub_ts, 1),
                        "cad_daddy_sha": str(rec.get("cad_daddy_sha") or ""),
                    }
                )

    # Optional runs.log ingestion via sw_watch.
    runs_log_summary: dict[str, Any] | None = None
    if runs_roots:
        rows = sw_watch.run_logs([str(r) for r in runs_roots], logs_dir / "runs.log")
        sw_res = sw_watch.sort(rows, window_start, prior_fault_kinds, crashed=None)
        runs_log_summary = {
            "jobs": sw_res["jobs"],
            "failed": sw_res["failed"],
            "new_kinds": len(sw_res["new"]),
            "recurring_kinds": len(sw_res["again"]),
        }
        for label in ("new", "again"):
            for k, g in sw_res[label].items():
                target = fault_groups.setdefault(
                    k,
                    {
                        "kind": k,
                        "is_new": label == "new",
                        "count": 0,
                        "example": str(g.get("example") or "")[:240],
                        "scripts": list(g.get("scripts") or [])[:5],
                        "evidence": [],
                    },
                )
                target["count"] += int(g.get("count") or 0)
                if len(target["evidence"]) < MAX_EVIDENCE_ITEMS:
                    target["evidence"].append(
                        {"source": "runs.log", "folders": g.get("folders", []), "last": g.get("last", "")}
                    )

    # Duration stats & regression detection.
    duration_stats: dict[str, dict[str, Any]] = {}
    regressions: list[dict[str, Any]] = []
    for script_lbl, durs in sorted(window_durations.items()):
        p50 = _percentile(durs, 0.50)
        p95 = _percentile(durs, 0.95)
        entry: dict[str, Any] = {"samples": len(durs), "p50_s": p50, "p95_s": p95}
        base = baseline_durations.get(script_lbl, [])
        if len(base) >= MIN_BASELINE_SAMPLES:
            base_p50 = _percentile(base, 0.50)
            base_p95 = _percentile(base, 0.95)
            entry["baseline_samples"] = len(base)
            entry["baseline_p50_s"] = base_p50
            entry["baseline_p95_s"] = base_p95
            if base_p50 > 0 and p50 >= base_p50 * REGRESSION_RATIO and (p50 - base_p50) >= REGRESSION_MIN_DELTA_S:
                ratio = round(p50 / base_p50, 2)
                entry["regression_ratio"] = ratio
                regressions.append(
                    {
                        "script": script_lbl,
                        "p50_s": p50,
                        "baseline_p50_s": base_p50,
                        "ratio": ratio,
                        "samples": len(durs),
                        "baseline_samples": len(base),
                    }
                )
        duration_stats[script_lbl] = entry

    # Lease health from lease-history.jsonl.
    lease_stats = {
        "events": len(lease_events_window),
        "acquires": 0,
        "releases": 0,
        "forced_releases": 0,
        "pruned_expired": 0,
    }
    forced_lease_ev: list[dict[str, Any]] = []
    pruned_lease_ev: list[dict[str, Any]] = []
    for ln, rec in lease_events_window:
        ev = str(rec.get("event") or "")
        if ev == "acquire":
            lease_stats["acquires"] += 1
        elif ev == "release":
            lease_stats["releases"] += 1
            if rec.get("forced") is True:
                lease_stats["forced_releases"] += 1
                if len(forced_lease_ev) < MAX_EVIDENCE_ITEMS:
                    forced_lease_ev.append(
                        {"lease_id": rec.get("lease_id", ""), "lease_history_line": ln, "ts": rec.get("ts")}
                    )
        elif ev in {"prune", "expired", "stale_reclaim"}:
            lease_stats["pruned_expired"] += 1
            if len(pruned_lease_ev) < MAX_EVIDENCE_ITEMS:
                pruned_lease_ev.append(
                    {"lease_id": rec.get("lease_id", ""), "lease_history_line": ln, "event": ev}
                )

    # Assemble ranked actionable findings.
    findings: list[dict[str, Any]] = []
    for k, g in sorted(fault_groups.items(), key=lambda kv: (not kv[1]["is_new"], -kv[1]["count"], kv[0])):
        sev = "high" if g["is_new"] or g["count"] >= 2 else "medium"
        findings.append(
            {
                "id": _fingerprint("job_failure", k),
                "severity": sev,
                "category": "job_failure",
                "is_new": g["is_new"],
                "count": g["count"],
                "kind": k,
                "summary": f"{'New' if g['is_new'] else 'Recurring'} job failure x{g['count']}: {k}",
                "example": g["example"],
                "scripts": g["scripts"],
                "evidence": g["evidence"],
            }
        )

    if lost_evidence:
        findings.append(
            {
                "id": _fingerprint("job_lost", "lost_runners"),
                "severity": "high",
                "category": "job_lost",
                "count": len(lost_evidence),
                "summary": f"{len(lost_evidence)} detached job(s) ended in `lost` state (runner vanished or died)",
                "evidence": lost_evidence,
            }
        )

    if stall_evidence:
        findings.append(
            {
                "id": _fingerprint("stall_detected", "solidworks_stalls"),
                "severity": "high",
                "category": "stall_detected",
                "count": len(stall_evidence),
                "summary": f"{len(stall_evidence)} job(s) recorded SolidWorks stall file(s)",
                "evidence": stall_evidence,
            }
        )

    if orphaned_evidence:
        findings.append(
            {
                "id": _fingerprint("orphaned_submission", "never_started"),
                "severity": "medium",
                "category": "orphaned_submission",
                "count": len(orphaned_evidence),
                "summary": f"{len(orphaned_evidence)} submitted job(s) never started after {int(ORPHAN_GRACE_S)}s",
                "evidence": orphaned_evidence,
            }
        )

    for reg in regressions:
        findings.append(
            {
                "id": _fingerprint("duration_regression", reg["script"]),
                "severity": "medium",
                "category": "duration_regression",
                "count": reg["samples"],
                "summary": (
                    f"Duration regression on {reg['script']}: "
                    f"p50 {reg['p50_s']}s vs baseline {reg['baseline_p50_s']}s ({reg['ratio']}x)"
                ),
                "evidence": [reg],
            }
        )

    if forced_lease_ev:
        findings.append(
            {
                "id": _fingerprint("lease_forced_release", "forced"),
                "severity": "medium",
                "category": "lease_forced_release",
                "count": lease_stats["forced_releases"],
                "summary": f"{lease_stats['forced_releases']} VM lease(s) required forced release",
                "evidence": forced_lease_ev,
            }
        )

    if pruned_lease_ev:
        findings.append(
            {
                "id": _fingerprint("lease_expired", "pruned"),
                "severity": "low",
                "category": "lease_expired",
                "count": lease_stats["pruned_expired"],
                "summary": f"{lease_stats['pruned_expired']} VM lease(s) expired/pruned without clean release",
                "evidence": pruned_lease_ev,
            }
        )

    malformed_ev_lines = inc_malformed if events_start_offset > 0 else all_malformed
    corrupt_total = len(malformed_ev_lines) + len(lease_malformed) + len(corrupt_manifests)
    if corrupt_total > 0:
        findings.append(
            {
                "id": _fingerprint("log_corruption", "malformed"),
                "severity": "low",
                "category": "log_corruption",
                "count": corrupt_total,
                "summary": (
                    f"Malformed telemetry detected: {len(malformed_ev_lines)} event line(s), "
                    f"{len(lease_malformed)} lease line(s), {len(corrupt_manifests)} manifest(s)"
                ),
                "evidence": [
                    {
                        "events_malformed_lines": malformed_ev_lines[:10],
                        "lease_malformed_lines": lease_malformed[:10],
                        "corrupt_manifests": corrupt_manifests[:5],
                    }
                ],
            }
        )

    finished_statuses = [str(rec.get("status") or "") for _, rec in finished_by_id.values()]
    jobs_summary = {
        "submitted": len(submitted_by_id),
        "started": len(started_ids),
        "finished": len(finished_by_id) + len(manifest_failed_ids),
        "succeeded": sum(s == "succeeded" for s in finished_statuses),
        "failed": sum(s == "failed" for s in finished_statuses) + len(manifest_failed_ids),
        "cancelled": sum(s == "cancelled" for s in finished_statuses),
        "lost": max(sum(s == "lost" for s in finished_statuses), len(lost_evidence)),
        "orphaned": len(orphaned_evidence),
        "stalls": len(stall_evidence),
        "cancel_requests": len(cancel_requested_ids),
    }

    new_activity = bool(
        window_events
        or lease_events_window
        or malformed_ev_lines
        or lease_malformed
        or manifest_failed_ids
        or (events_start_offset == 0 and recent_manifest_count > 0)
        or (runs_log_summary and runs_log_summary["jobs"] > 0)
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "logs_dir": str(logs_dir),
        "leases_dir": str(leases_dir) if leases_dir is not None else "",
        "window": {
            "since_ts": round(window_start, 3),
            "since_iso": _iso_utc(window_start),
            "until_ts": round(now, 3),
            "until_iso": _iso_utc(now),
        },
        "cad_daddy_shas": sorted(shas_seen),
        "new_activity": new_activity,
        "actionable": len(findings) > 0,
        "jobs": jobs_summary,
        "leases": lease_stats,
        "durations": duration_stats,
        "runs_log": runs_log_summary,
        "findings": findings,
        "cursors": {
            "events": events_cursor,
            "leases": leases_cursor,
        },
    }


def format_friction_text(report: dict[str, Any]) -> str:
    w = report["window"]
    j = report["jobs"]
    l = report["leases"]
    lines = [
        f"cad friction ({w['since_iso']} -> {w['until_iso']})",
        f"  jobs: {j['submitted']} submitted, {j['finished']} finished "
        f"({j['succeeded']} ok, {j['failed']} failed, {j['cancelled']} cancelled, "
        f"{j['lost']} lost, {j['orphaned']} orphaned, {j['stalls']} stalls)",
        f"  leases: {l['acquires']} acquired, {l['releases']} released "
        f"({l['forced_releases']} forced, {l['pruned_expired']} expired)",
    ]
    findings = report.get("findings") or []
    if not findings:
        lines.append("  status: quiet / no actionable friction")
        return "\n".join(lines)
    lines.append(f"  findings ({len(findings)}):")
    for f in findings:
        lines.append(f"    [{f['severity'].upper():6}] ({f['category']}) {f['summary']}")
    return "\n".join(lines)
