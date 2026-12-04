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
import stat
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
MAX_RUNS_LOG_BYTES = 4 * 1024 * 1024
DEFAULT_SINCE_HOURS = 24.0
MAX_SINCE_HOURS = 87600.0  # 10 years
DEFAULT_BASELINE_DAYS = 14.0
MIN_BASELINE_SAMPLES = 3
MAX_BASELINE_SAMPLES_PER_SCRIPT = 50
MAX_PRIOR_FAULT_KINDS = 500
REGRESSION_RATIO = 1.5
REGRESSION_MIN_DELTA_S = 5.0
ORPHAN_GRACE_S = 120.0
STALE_RUNNING_S = 300.0
MAX_EVIDENCE_ITEMS = 10
CURSOR_HEAD_BYTES = 4096
CURSOR_TAIL_BYTES = 256
STATE_RETENTION_S = 30.0 * 86400.0

TERMINAL_EVENTS = frozenset({"job_finished", "job_failed", "job_cancelled", "job_lost"})

# Strip ANSI escapes, C0/C1 control chars, Unicode bidi overrides, and zero-width chars.
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
_UNSAFE_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)


def sanitize_text(text: str, max_len: int = 240) -> str:
    """Strip control, ANSI, bidi, and zero-width characters for safe terminal/log display."""
    s = _ANSI_RE.sub("", text or "")
    s = s.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    s = _UNSAFE_CHARS_RE.sub("", s)
    return " ".join(s.split())[:max_len]


def validate_since_hours(since_hours: float) -> float:
    val = float(since_hours)
    if not math.isfinite(val) or val <= 0.0 or val > MAX_SINCE_HOURS:
        raise ValueError(f"--since-hours must be finite and in (0, {int(MAX_SINCE_HOURS)}], got {since_hours!r}")
    return val


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fingerprint(category: str, key: str) -> str:
    return hashlib.sha256(f"{category}:{key}".encode("utf-8")).hexdigest()[:12]


def _script_label(raw: str) -> str:
    s = sanitize_text(raw or "", max_len=240)
    if not s:
        return "<unknown>"
    parts = [p for p in re.split(r"[\\/]+", s) if p]
    if not parts:
        return "<unknown>"
    return "/".join(parts[-2:]) if len(parts) >= 2 else parts[-1]


def _num(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _terminal_status(rec: dict[str, Any]) -> str | None:
    """Normalize all real runner/reconciler terminal event names into succeeded|failed|cancelled|lost."""
    ev = str(rec.get("event") or "")
    if ev == "job_failed":
        return "failed"
    if ev == "job_cancelled":
        return "cancelled"
    if ev == "job_lost":
        return "lost"
    if ev == "job_finished":
        st = str(rec.get("status") or "").strip().lower()
        if st in {"succeeded", "failed", "cancelled", "lost"}:
            return st
        ec = rec.get("exit_code")
        return "succeeded" if ec in (None, 0) else "failed"
    return None


def _open_verified_regular_file(path: Path, root: Path) -> tuple[int, os.stat_result] | None:
    """Verify path stays inside canonical root without symlinks and open with O_NOFOLLOW + fstat."""
    try:
        root_real = root.resolve()
        rel = path.relative_to(root)
        cur = root
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return None
        real = path.resolve()
        if real != root_real and root_real not in real.parents:
            return None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(real), flags)
    except (OSError, ValueError):
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        # Double-check symlink/reparse point via lstat matching opened file.
        lst = os.lstat(str(real))
        if not stat.S_ISREG(lst.st_mode):
            os.close(fd)
            return None
        if st.st_ino and lst.st_ino and (st.st_ino != lst.st_ino or st.st_dev != lst.st_dev):
            os.close(fd)
            return None
        return fd, st
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _sha256_slice(f: Any, start: int, length: int) -> str:
    if length <= 0:
        return ""
    f.seek(start)
    remaining = length
    h = hashlib.sha256()
    while remaining > 0:
        chunk = f.read(min(65536, remaining))
        if not chunk:
            break
        h.update(chunk)
        remaining -= len(chunk)
    return h.hexdigest()


def _verify_saved_cursor(
    f: Any,
    st: os.stat_result,
    saved: dict[str, Any] | None,
) -> tuple[int, int, bool]:
    """Validate saved cursor against opened handle. Returns (start_offset, start_line, resumed)."""
    if not isinstance(saved, dict) or not saved.get("established"):
        return 0, 0, False
    try:
        saved_offset = int(saved.get("offset", -1))
        saved_lines = int(saved.get("lines", 0))
        saved_inode = int(saved.get("inode", 0))
    except (TypeError, ValueError):
        return 0, 0, False
    if saved_offset < 0 or saved_lines < 0 or st.st_size < saved_offset:
        return 0, 0, False
    cur_inode = int(getattr(st, "st_ino", 0))
    if saved_inode and cur_inode and saved_inode != cur_inode:
        return 0, 0, False
    if saved_offset == 0:
        # Established empty-file cursor: resume from byte 0 in incremental mode!
        return 0, 0, True

    # Verify head and boundary tail hashes to defeat in-place truncation+regrowth and st_ino==0.
    head_len = min(CURSOR_HEAD_BYTES, saved_offset)
    tail_len = min(CURSOR_TAIL_BYTES, saved_offset)
    saved_head = str(saved.get("head_sha256") or "")
    saved_tail = str(saved.get("tail_sha256") or "")
    if not saved_head or not saved_tail:
        return 0, 0, False
    if _sha256_slice(f, 0, head_len) != saved_head:
        return 0, 0, False
    if _sha256_slice(f, saved_offset - tail_len, tail_len) != saved_tail:
        return 0, 0, False
    return saved_offset, saved_lines, True


def _build_cursor(f: Any, st: os.stat_result, offset: int, lines: int) -> dict[str, Any]:
    head_len = min(CURSOR_HEAD_BYTES, offset)
    tail_len = min(CURSOR_TAIL_BYTES, offset)
    return {
        "established": True,
        "inode": int(getattr(st, "st_ino", 0)),
        "size": int(st.st_size),
        "offset": int(offset),
        "lines": int(lines),
        "head_sha256": _sha256_slice(f, 0, head_len) if head_len else "",
        "tail_sha256": _sha256_slice(f, offset - tail_len, tail_len) if tail_len else "",
    }


def _stream_jsonl_once(
    path: Path,
    root: Path,
    *,
    saved_cursor: dict[str, Any] | None = None,
) -> tuple[list[tuple[int, dict[str, Any]]], list[tuple[int, float | None]], dict[str, Any], bool]:
    """Single-pass, snapshot-bounded JSONL reader from one opened file descriptor.

    Returns (records, malformed_complete_lines_with_neighbor_ts, new_cursor, resumed_cursor).
    Unterminated trailing lines (in-flight writes) are held back without advancing offset or
    emitting false log_corruption findings.
    """
    empty_cursor = {
        "established": True,
        "inode": 0,
        "size": 0,
        "offset": 0,
        "lines": 0,
        "head_sha256": "",
        "tail_sha256": "",
    }
    opened = _open_verified_regular_file(path, root)
    if opened is None:
        return [], [], empty_cursor, bool(isinstance(saved_cursor, dict) and saved_cursor.get("established"))

    fd, st = opened
    records: list[tuple[int, dict[str, Any]]] = []
    malformed: list[tuple[int, float | None]] = []
    snapshot_end = int(st.st_size)

    with os.fdopen(fd, "rb") as f:
        start_offset, line_no, resumed = _verify_saved_cursor(f, st, saved_cursor)
        f.seek(start_offset)
        pos = start_offset
        final_offset = start_offset
        last_ts: float | None = None

        while pos < snapshot_end:
            to_read = min(MAX_JSONL_LINE_BYTES + 1, snapshot_end - pos)
            raw = f.readline(to_read)
            if not raw:
                break
            line_start = pos
            pos += len(raw)

            if not raw.endswith(b"\n"):
                if len(raw) > MAX_JSONL_LINE_BYTES:
                    # Check if a newline exists before snapshot_end; if not, keep pending!
                    found_nl = False
                    while pos < snapshot_end:
                        chunk = f.read(min(65536, snapshot_end - pos))
                        if not chunk:
                            break
                        nl = chunk.find(b"\n")
                        if nl != -1:
                            pos += nl + 1
                            f.seek(pos)
                            found_nl = True
                            break
                        pos += len(chunk)
                    if not found_nl:
                        # Unterminated oversized write still in flight; do not advance offset.
                        break
                    line_no += 1
                    malformed.append((line_no, last_ts))
                    final_offset = pos
                    continue
                # Normal-sized unterminated tail: treat as in-flight write, leave offset at line_start.
                final_offset = line_start
                break

            line_no += 1
            final_offset = pos
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                malformed.append((line_no, last_ts))
                continue
            if isinstance(obj, dict):
                ts = _num(obj.get("ts"))
                if ts is not None:
                    last_ts = ts
                records.append((line_no, obj))
            else:
                malformed.append((line_no, last_ts))

        new_cursor = _build_cursor(f, st, final_offset, line_no)
        return records, malformed, new_cursor, resumed


def _read_manifests_light(
    logs_dir: Path,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, int]]]:
    """Read minimal needed fields from jobs/<id>/manifest.json via verified O_NOFOLLOW handles."""
    jobs_dir = logs_dir / "jobs"
    manifests: dict[str, dict[str, Any]] = {}
    corrupt: list[tuple[str, int]] = []
    if not jobs_dir.exists() or jobs_dir.is_symlink() or not jobs_dir.is_dir():
        return manifests, corrupt
    try:
        entries = sorted(jobs_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return manifests, corrupt

    for entry in entries:
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
            continue
        mf_path = entry / "manifest.json"
        opened = _open_verified_regular_file(mf_path, logs_dir)
        if opened is None:
            continue
        fd, st = opened
        mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
        try:
            if st.st_size > MAX_MANIFEST_BYTES:
                os.close(fd)
                corrupt.append((entry.name, mtime_ns))
                continue
            with os.fdopen(fd, "rb") as f:
                raw = f.read(MAX_MANIFEST_BYTES + 1)
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            corrupt.append((entry.name, mtime_ns))
            continue
        if not isinstance(data, dict):
            corrupt.append((entry.name, mtime_ns))
            continue
        jid = str(data.get("job_id") or entry.name)
        stalls = data.get("stall_files")
        stall_list = [sanitize_text(str(s), 160) for s in stalls[:5]] if isinstance(stalls, list) else []
        manifests[jid] = {
            "job_id": jid,
            "path": str(mf_path),
            "status": str(data.get("status") or ""),
            "script": str(data.get("script") or ""),
            "error": str(data.get("error") or ""),
            "exit_code": data.get("exit_code"),
            "cad_daddy_sha": str(data.get("cad_daddy_sha") or ""),
            "stall_files": stall_list,
            "stall_count": len(stalls) if isinstance(stalls, list) else 0,
            "created_at": _num(data.get("created_at")),
            "started_at": _num(data.get("started_at")),
            "heartbeat_at": _num(data.get("heartbeat_at")),
            "updated_at": _num(data.get("updated_at")),
            "finished_at": _num(data.get("finished_at")),
            "mtime_ns": mtime_ns,
        }
    return manifests, corrupt


def _safe_read_runs_logs(roots: list[Path], logs_dir: Path, window_start: float, now: float) -> dict[str, Any]:
    """Read deduplicated, verified, size-capped runs.log files without following symlinks."""
    seen_real: set[Path] = set()
    rows: list[dict[str, Any]] = []

    def _ingest_file(p: Path, root: Path) -> None:
        opened = _open_verified_regular_file(p, root)
        if opened is None:
            return
        fd, st = opened
        try:
            real = p.resolve()
            if real in seen_real or st.st_size > MAX_RUNS_LOG_BYTES:
                os.close(fd)
                return
            seen_real.add(real)
            with os.fdopen(fd, "rb") as f:
                text = f.read(MAX_RUNS_LOG_BYTES).decode("utf-8", errors="replace")
            rows.extend(sw_watch.parse(text, str(p.parent)))
        except OSError:
            pass

    _ingest_file(logs_dir / "runs.log", logs_dir)
    for root in roots:
        if not root.exists() or root.is_symlink() or not root.is_dir():
            continue
        for here, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if d not in sw_watch.SKIP and not (Path(here) / d).is_symlink()]
            if "runs.log" in files:
                _ingest_file(Path(here) / "runs.log", root)

    recent = [r for r in rows if window_start <= r["start"] <= now + 300.0]
    groups: dict[str, dict[str, Any]] = {}
    for r in recent:
        if r["ok"]:
            continue
        k = sw_watch.kind(r["outcome"])
        g = groups.setdefault(k, {"kind": k, "count": 0, "example": sanitize_text(r["outcome"], 240), "scripts": []})
        g["count"] += 1
        sl = _script_label(r["script"])
        if sl not in g["scripts"] and len(g["scripts"]) < 5:
            g["scripts"].append(sl)
    return {
        "jobs": len(recent),
        "failed": sum(not r["ok"] for r in recent),
        "groups": groups,
    }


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


def _prune_ts_map(mapping: dict[str, Any], cutoff_ts: float) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in mapping.items():
        if isinstance(v, (int, float)) and v >= cutoff_ts:
            out[k] = v
        elif isinstance(v, dict):
            ts = _num(v.get("seen_ts")) or _num(v.get("first_seen_ts")) or 0.0
            if ts >= cutoff_ts:
                out[k] = v
    return out


def analyze_friction(
    *,
    logs_dir: Path,
    leases_dir: Path | None = None,
    runs_roots: list[Path] | None = None,
    since_ts: float | None = None,
    until_ts: float | None = None,
    since_hours: float = DEFAULT_SINCE_HOURS,
    baseline_days: float = DEFAULT_BASELINE_DAYS,
    incremental_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analyze cad-daddy logs and lease history (pure read-only, single-pass, zero VM wakeups).

    When `incremental_state` is provided (from `daily_audit.py`), reads ONLY bytes appended after
    the verified saved cursors and reconciles persisted pending submissions / manifest states.
    """
    now = time.time() if until_ts is None else float(until_ts)
    if since_ts is None:
        sh = validate_since_hours(since_hours)
        window_start = now - sh * 3600.0
    else:
        window_start = float(since_ts)
    baseline_start = window_start - max(1.0, float(baseline_days)) * 86400.0
    retention_cutoff = now - STATE_RETENTION_S

    inc_mode = isinstance(incremental_state, dict)
    saved_cursors = incremental_state.get("cursors") if inc_mode and isinstance(incremental_state.get("cursors"), dict) else {}
    saved_ev_cursor = saved_cursors.get("events") if isinstance(saved_cursors.get("events"), dict) else None
    saved_lh_cursor = saved_cursors.get("leases") if isinstance(saved_cursors.get("leases"), dict) else None

    # 1. Single-pass read of events.jsonl from verified cursor (or from 0 on first run / cad friction).
    events_path = logs_dir / "events.jsonl"
    raw_events, raw_ev_malformed, events_cursor, ev_resumed = _stream_jsonl_once(
        events_path, logs_dir, saved_cursor=saved_ev_cursor if inc_mode else None
    )

    # Load prior baseline state if resuming incrementally; otherwise derive from pre-window records.
    prior_fault_kinds: set[str] = set()
    baseline_durations: dict[str, list[float]] = {}
    if inc_mode and ev_resumed:
        pf = incremental_state.get("prior_fault_kinds")
        if isinstance(pf, list):
            prior_fault_kinds.update(str(x) for x in pf[:MAX_PRIOR_FAULT_KINDS])
        bd = incremental_state.get("baseline_durations")
        if isinstance(bd, dict):
            for k, vals in bd.items():
                if isinstance(vals, list):
                    clean = [v for v in (_num(x) for x in vals) if v is not None and v >= 0]
                    if clean:
                        baseline_durations[str(k)] = clean[-MAX_BASELINE_SAMPLES_PER_SCRIPT:]

    window_events: list[tuple[int, dict[str, Any]]] = []
    window_ev_malformed: list[int] = []
    all_terminal_event_ids: set[str] = set()
    all_started_or_terminal_ids: set[str] = set()

    prev_terminal_ids: set[str] = set()
    if inc_mode and isinstance(incremental_state.get("terminal_jobs"), dict):
        prev_terminal_ids.update(str(k) for k in incremental_state["terminal_jobs"].keys())
        all_terminal_event_ids.update(prev_terminal_ids)
        all_started_or_terminal_ids.update(prev_terminal_ids)

    ev_rotated = bool(inc_mode and not ev_resumed and isinstance(saved_ev_cursor, dict) and saved_ev_cursor.get("established"))
    if inc_mode and (ev_resumed or ev_rotated):
        # Every record read past the verified cursor (or in a rotated replacement file) is new
        # regardless of guest/host clock skew.
        window_events = raw_events
        window_ev_malformed = [ln for ln, _ in raw_ev_malformed]
        for _, rec in raw_events:
            jid = str(rec.get("job_id") or "")
            if jid and (rec.get("event") == "job_started" or _terminal_status(rec) is not None):
                all_started_or_terminal_ids.add(jid)
    else:
        for ln, rec in raw_events:
            jid = str(rec.get("job_id") or "")
            term = _terminal_status(rec)
            if jid and (rec.get("event") == "job_started" or term is not None):
                all_started_or_terminal_ids.add(jid)
            if jid and term is not None:
                all_terminal_event_ids.add(jid)
            ts = _num(rec.get("ts"))
            if ts is None:
                continue
            if window_start <= ts <= now + 300.0:
                window_events.append((ln, rec))
            elif baseline_start <= ts < window_start:
                if term in {"failed", "lost"}:
                    err = str(rec.get("error") or rec.get("reason") or "").strip()
                    prior_fault_kinds.add(sw_watch.kind(err or f"status={term} exit={rec.get('exit_code')}"))
                elif term == "succeeded":
                    dur = _num(rec.get("duration_s"))
                    if dur is not None and dur >= 0:
                        lbl = _script_label(str(rec.get("script") or ""))
                        buf = baseline_durations.setdefault(lbl, [])
                        buf.append(dur)
                        if len(buf) > MAX_BASELINE_SAMPLES_PER_SCRIPT:
                            del buf[:-MAX_BASELINE_SAMPLES_PER_SCRIPT]
        # Only count malformed lines whose surrounding position falls inside the active time window.
        for ln, neighbor_ts in raw_ev_malformed:
            if neighbor_ts is None or neighbor_ts >= window_start:
                window_ev_malformed.append(ln)

    # 2. Single-pass read of lease-history.jsonl.
    lease_events_window: list[tuple[int, dict[str, Any]]] = []
    window_lease_malformed: list[int] = []
    leases_cursor = {
        "established": True,
        "inode": 0,
        "size": 0,
        "offset": 0,
        "lines": 0,
        "head_sha256": "",
        "tail_sha256": "",
    }
    if leases_dir is not None:
        lh_path = leases_dir / "lease-history.jsonl"
        raw_lh, raw_lh_malformed, leases_cursor, lh_resumed = _stream_jsonl_once(
            lh_path, leases_dir, saved_cursor=saved_lh_cursor if inc_mode else None
        )
        if inc_mode and lh_resumed:
            lease_events_window = raw_lh
            window_lease_malformed = [ln for ln, _ in raw_lh_malformed]
        else:
            for ln, rec in raw_lh:
                ts = _num(rec.get("ts"))
                if ts is not None and window_start <= ts <= now + 300.0:
                    lease_events_window.append((ln, rec))
            for ln, neighbor_ts in raw_lh_malformed:
                if neighbor_ts is None or neighbor_ts >= window_start:
                    window_lease_malformed.append(ln)

    # 3. Read lightweight manifests (to enrich script names, catch launch/manifest-only failures, stalls, unreconciled lost).
    manifests, corrupt_manifests_raw = _read_manifests_light(logs_dir)
    prev_corrupt_mfs = (
        incremental_state.get("corrupt_manifests")
        if inc_mode and isinstance(incremental_state.get("corrupt_manifests"), dict)
        else {}
    )
    new_corrupt_manifests: list[str] = []
    next_corrupt_mfs: dict[str, int] = {}
    for mf_id, mtime_ns in corrupt_manifests_raw:
        next_corrupt_mfs[mf_id] = mtime_ns
        if not inc_mode:
            if (mtime_ns / 1e9) >= window_start:
                new_corrupt_manifests.append(mf_id)
        elif prev_corrupt_mfs.get(mf_id) != mtime_ns:
            new_corrupt_manifests.append(mf_id)

    # 4. Aggregate window events (handling ALL runner terminal events: job_finished, job_failed, job_cancelled, job_lost).
    submitted_ids: set[str] = set()
    started_ids: set[str] = set()
    cancel_requested_ids: set[str] = set()
    succeeded_ids: set[str] = set()
    failed_ids: set[str] = set()
    cancelled_ids: set[str] = set()
    lost_ids: set[str] = set()
    stalled_ids: set[str] = set()
    orphaned_ids: set[str] = set()

    window_durations: dict[str, list[float]] = {}
    fault_groups: dict[str, dict[str, Any]] = {}
    lost_evidence: list[dict[str, Any]] = []
    stall_evidence: list[dict[str, Any]] = []
    shas_seen: set[str] = set()

    pending_submissions: dict[str, dict[str, Any]] = {}
    if inc_mode and isinstance(incremental_state.get("pending_submissions"), dict):
        pending_submissions = _prune_ts_map(dict(incremental_state["pending_submissions"]), retention_cutoff)

    next_terminal_jobs: dict[str, float] = {}
    if inc_mode and isinstance(incremental_state.get("terminal_jobs"), dict):
        next_terminal_jobs = _prune_ts_map(dict(incremental_state["terminal_jobs"]), retention_cutoff)

    def _record_failure(
        jid: str,
        script_lbl: str,
        err: str,
        sha: str,
        *,
        event_line: int | None = None,
        manifest_path: str | None = None,
        exit_code: Any = None,
    ) -> None:
        failed_ids.add(jid or f"line-{event_line}")
        k = sw_watch.kind(err)
        g = fault_groups.setdefault(
            k,
            {
                "kind": k,
                "is_new": k not in prior_fault_kinds,
                "count": 0,
                "example": sanitize_text(err, 240),
                "scripts": [],
                "job_ids": [],
                "evidence": [],
            },
        )
        g["count"] += 1
        if script_lbl not in g["scripts"] and len(g["scripts"]) < 5:
            g["scripts"].append(script_lbl)
        if jid and jid not in g["job_ids"] and len(g["job_ids"]) < 20:
            g["job_ids"].append(jid)
        if len(g["evidence"]) < MAX_EVIDENCE_ITEMS:
            ev_rec: dict[str, Any] = {"job_id": jid, "script": script_lbl, "exit_code": exit_code, "cad_daddy_sha": sha}
            if event_line is not None:
                ev_rec["event_line"] = event_line
            if manifest_path is not None:
                ev_rec["manifest_path"] = manifest_path
            g["evidence"].append(ev_rec)

    def _record_lost(
        jid: str,
        script_lbl: str,
        reason: str,
        sha: str,
        *,
        event_line: int | None = None,
        manifest_path: str | None = None,
    ) -> None:
        key = jid or f"line-{event_line}"
        if key in lost_ids:
            return
        lost_ids.add(key)
        if len(lost_evidence) < MAX_EVIDENCE_ITEMS:
            ev_rec: dict[str, Any] = {
                "job_id": jid,
                "script": script_lbl,
                "error": sanitize_text(reason, 200),
                "cad_daddy_sha": sha,
            }
            if event_line is not None:
                ev_rec["event_line"] = event_line
            if manifest_path is not None:
                ev_rec["manifest_path"] = manifest_path
            lost_evidence.append(ev_rec)

    def _record_stall(
        jid: str,
        script_lbl: str,
        stalls: list[str],
        sha: str,
        *,
        event_line: int | None = None,
        manifest_path: str | None = None,
    ) -> None:
        key = jid or f"line-{event_line}"
        if key in stalled_ids:
            return
        stalled_ids.add(key)
        if len(stall_evidence) < MAX_EVIDENCE_ITEMS:
            ev_rec: dict[str, Any] = {
                "job_id": jid,
                "script": script_lbl,
                "stall_files": [sanitize_text(str(s), 160) for s in stalls[:5]],
                "cad_daddy_sha": sha,
            }
            if event_line is not None:
                ev_rec["event_line"] = event_line
            if manifest_path is not None:
                ev_rec["manifest_path"] = manifest_path
            stall_evidence.append(ev_rec)

    window_terminal_event_ids: set[str] = set()
    for ln, rec in window_events:
        sha = sanitize_text(str(rec.get("cad_daddy_sha") or ""), 40)
        if sha and sha != "unknown":
            shas_seen.add(sha)
        ev = str(rec.get("event") or "")
        jid = sanitize_text(str(rec.get("job_id") or ""), 80)
        mf_ref = manifests.get(jid) if jid else None
        script_raw = str(rec.get("script") or (mf_ref["script"] if mf_ref else ""))
        script_lbl = _script_label(script_raw)

        if ev == "job_submitted" and jid:
            submitted_ids.add(jid)
            sub_ts = _num(rec.get("ts"))
            # Use host-observed `now` when guest/producer clock is ahead of host so ahead-skewed jobs
            # still age cleanly into orphan detection.
            eff_ts = min(sub_ts, now) if sub_ts is not None else now
            pending_submissions.setdefault(
                jid,
                {
                    "first_seen_ts": round(eff_ts, 3),
                    "event_line": ln,
                    "script": script_lbl,
                    "cad_daddy_sha": sha,
                },
            )
        elif ev == "job_started" and jid:
            started_ids.add(jid)
            pending_submissions.pop(jid, None)
        elif ev == "job_cancel_requested" and jid:
            cancel_requested_ids.add(jid)
        else:
            term = _terminal_status(rec)
            if term is None:
                continue
            already_reported = bool(jid and jid in prev_terminal_ids)
            if jid:
                window_terminal_event_ids.add(jid)
                all_terminal_event_ids.add(jid)
                next_terminal_jobs[jid] = round(now, 3)
                pending_submissions.pop(jid, None)
            if already_reported:
                continue
            if term == "succeeded":
                succeeded_ids.add(jid or f"line-{ln}")
                dur = _num(rec.get("duration_s"))
                if dur is not None and dur >= 0:
                    window_durations.setdefault(script_lbl, []).append(dur)
            elif term == "cancelled":
                cancelled_ids.add(jid or f"line-{ln}")
            elif term == "failed":
                err = str(rec.get("error") or rec.get("reason") or "").strip() or f"exit_code={rec.get('exit_code')}"
                _record_failure(jid, script_lbl, err, sha, event_line=ln, exit_code=rec.get("exit_code"))
            elif term == "lost":
                reason = str(rec.get("reason") or rec.get("error") or "runner lost").strip()
                _record_lost(jid, script_lbl, reason, sha, event_line=ln)

            stalls = rec.get("stall_files") or []
            if isinstance(stalls, list) and stalls:
                _record_stall(jid, script_lbl, [str(s) for s in stalls], sha, event_line=ln)

    # 5. Reconcile manifest state transitions (catches status-only launch failures, manifest-only lost/stalls,
    #    and unreconciled stale `running` manifests without double-reporting across consecutive audits).
    prev_manifest_states = (
        incremental_state.get("manifest_states")
        if inc_mode and isinstance(incremental_state.get("manifest_states"), dict)
        else {}
    )
    next_manifest_states: dict[str, dict[str, Any]] = {}
    manifest_transitions = 0

    for jid, mf in manifests.items():
        mf_status = mf["status"]
        # Detect unreconciled stale running manifest (read-only mirror of jobs.reconcile_job).
        effective_status = mf_status
        stale_reason = ""
        hb = mf["heartbeat_at"] or mf["started_at"] or mf["created_at"]
        if mf_status == "running" and hb is not None and (now - hb) > STALE_RUNNING_S:
            effective_status = "lost"
            stale_reason = f"runner heartbeat stale ({int(now - hb)}s > {int(STALE_RUNNING_S)}s; unreconciled)"

        if effective_status != "queued":
            pending_submissions.pop(jid, None)

        prev_st = prev_manifest_states.get(jid) if isinstance(prev_manifest_states.get(jid), dict) else None
        prev_status = str(prev_st.get("status") or "") if prev_st else ""
        prev_stalls = int(prev_st.get("stall_count") or 0) if prev_st else 0

        next_manifest_states[jid] = {
            "status": effective_status,
            "stall_count": mf["stall_count"],
            "seen_ts": round(now, 3),
        }

        ts_candidates = [mf["finished_at"], mf["updated_at"], mf["heartbeat_at"], mf["started_at"], mf["created_at"]]
        latest_ts = max((t for t in ts_candidates if t is not None), default=None)

        if inc_mode:
            status_changed = effective_status != prev_status
            stalls_added = mf["stall_count"] > prev_stalls
        else:
            in_win = latest_ts is not None and window_start <= latest_ts <= now + 300.0
            status_changed = in_win or (effective_status == "lost" and stale_reason != "")
            stalls_added = in_win and mf["stall_count"] > 0

        if not (status_changed or stalls_added):
            continue

        mf_sha = sanitize_text(mf["cad_daddy_sha"], 40)
        if mf_sha and mf_sha != "unknown":
            shas_seen.add(mf_sha)
        script_lbl = _script_label(mf["script"])

        # Only synthesize from manifest if NO terminal event exists anywhere in history for this job.
        if status_changed and jid not in all_terminal_event_ids:
            manifest_transitions += 1
            if effective_status == "failed":
                err = mf["error"].strip() or f"exit_code={mf['exit_code']}"
                _record_failure(jid, script_lbl, err, mf_sha, manifest_path=mf["path"], exit_code=mf["exit_code"])
                next_terminal_jobs[jid] = round(now, 3)
            elif effective_status == "lost":
                reason = mf["error"].strip() or stale_reason or "runner lost"
                _record_lost(jid, script_lbl, reason, mf_sha, manifest_path=mf["path"])
                if mf_status == "lost":
                    next_terminal_jobs[jid] = round(now, 3)
            elif effective_status == "cancelled":
                cancelled_ids.add(jid)
                next_terminal_jobs[jid] = round(now, 3)

        if stalls_added and mf["stall_files"] and jid not in stalled_ids and jid not in window_terminal_event_ids:
            manifest_transitions += 1
            _record_stall(jid, script_lbl, mf["stall_files"], mf_sha, manifest_path=mf["path"])

    # 6. Orphaned submissions (persisted across incremental runs; uses host-bounded observation time).
    orphaned_evidence: list[dict[str, Any]] = []
    for jid in list(pending_submissions.keys()):
        info = pending_submissions[jid]
        if jid in all_started_or_terminal_ids:
            pending_submissions.pop(jid, None)
            continue
        mf_ref = manifests.get(jid)
        mf_status = mf_ref["status"] if mf_ref else "missing"
        if mf_status not in {"queued", "missing"}:
            pending_submissions.pop(jid, None)
            continue
        first_ts = _num(info.get("first_seen_ts")) or now
        age_s = now - first_ts
        if age_s < ORPHAN_GRACE_S:
            continue
        orphaned_ids.add(jid)
        pending_submissions.pop(jid, None)
        if len(orphaned_evidence) < MAX_EVIDENCE_ITEMS:
            orphaned_evidence.append(
                {
                    "job_id": jid,
                    "event_line": info.get("event_line"),
                    "script": str(info.get("script") or "<unknown>"),
                    "manifest_status": mf_status,
                    "age_s": round(age_s, 1),
                    "cad_daddy_sha": str(info.get("cad_daddy_sha") or ""),
                }
            )

    # 7. Optional runs.log ingestion (deduplicated, safe regular files, kept in separate category).
    runs_log_summary: dict[str, Any] | None = None
    runs_log_groups: dict[str, dict[str, Any]] = {}
    if runs_roots:
        rl = _safe_read_runs_logs(runs_roots, logs_dir, window_start, now)
        runs_log_groups = rl["groups"]
        runs_log_summary = {
            "jobs": rl["jobs"],
            "failed": rl["failed"],
            "failure_kinds": len(runs_log_groups),
        }

    # 8. Duration stats & regression detection (plus rolling baseline update for next incremental run).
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

    # Update rolling baseline state with this window's successes & fault kinds.
    next_baseline_durations: dict[str, list[float]] = {
        k: list(v[-MAX_BASELINE_SAMPLES_PER_SCRIPT:]) for k, v in baseline_durations.items()
    }
    for script_lbl, durs in window_durations.items():
        buf = next_baseline_durations.setdefault(script_lbl, [])
        buf.extend(durs)
        if len(buf) > MAX_BASELINE_SAMPLES_PER_SCRIPT:
            del buf[:-MAX_BASELINE_SAMPLES_PER_SCRIPT]
    next_prior_fault_kinds = sorted(prior_fault_kinds | set(fault_groups.keys()))[-MAX_PRIOR_FAULT_KINDS:]

    # 9. Lease health from lease-history.jsonl.
    lease_stats = {
        "events": len(lease_events_window),
        "acquires": 0,
        "releases": 0,
        "forced_releases": 0,
        "pruned_expired": 0,
    }
    forced_lease_ev: list[dict[str, Any]] = []
    pruned_lease_ev: list[dict[str, Any]] = []
    forced_lease_ids: list[str] = []
    pruned_lease_ids: list[str] = []
    for ln, rec in lease_events_window:
        ev = str(rec.get("event") or "")
        lid = sanitize_text(str(rec.get("lease_id") or ""), 80)
        if ev == "acquire":
            lease_stats["acquires"] += 1
        elif ev == "release":
            lease_stats["releases"] += 1
            if rec.get("forced") is True:
                lease_stats["forced_releases"] += 1
                forced_lease_ids.append(f"{lid}@{ln}")
                if len(forced_lease_ev) < MAX_EVIDENCE_ITEMS:
                    forced_lease_ev.append({"lease_id": lid, "lease_history_line": ln, "ts": rec.get("ts")})
        elif ev in {"prune", "expired", "stale_reclaim"}:
            lease_stats["pruned_expired"] += 1
            pruned_lease_ids.append(f"{lid}@{ln}")
            if len(pruned_lease_ev) < MAX_EVIDENCE_ITEMS:
                pruned_lease_ev.append({"lease_id": lid, "lease_history_line": ln, "event": ev})

    # 10. Assemble ranked actionable findings with incident-specific fingerprints & true distinct counts.
    findings: list[dict[str, Any]] = []
    for k, g in sorted(fault_groups.items(), key=lambda kv: (not kv[1]["is_new"], -kv[1]["count"], kv[0])):
        sev = "high" if g["is_new"] or g["count"] >= 2 else "medium"
        findings.append(
            {
                "id": _fingerprint("job_failure", f"{k}|{'|'.join(sorted(g['job_ids']))}"),
                "severity": sev,
                "category": "job_failure",
                "is_new": g["is_new"],
                "count": g["count"],
                "kind": sanitize_text(k, 160),
                "summary": f"{'New' if g['is_new'] else 'Recurring'} job failure x{g['count']}: {sanitize_text(k, 160)}",
                "example": g["example"],
                "scripts": g["scripts"],
                "evidence": g["evidence"],
            }
        )

    for k, g in sorted(runs_log_groups.items(), key=lambda kv: (-kv[1]["count"], kv[0])):
        findings.append(
            {
                "id": _fingerprint("runs_log_failure", f"{k}|{g['count']}"),
                "severity": "medium",
                "category": "runs_log_failure",
                "is_new": k not in prior_fault_kinds,
                "count": g["count"],
                "kind": sanitize_text(k, 160),
                "summary": f"runs.log failure x{g['count']}: {sanitize_text(k, 160)}",
                "example": g["example"],
                "scripts": g["scripts"],
                "evidence": [{"source": "runs.log", "scripts": g["scripts"]}],
            }
        )

    if lost_ids:
        findings.append(
            {
                "id": _fingerprint("job_lost", "|".join(sorted(lost_ids))),
                "severity": "high",
                "category": "job_lost",
                "count": len(lost_ids),
                "summary": f"{len(lost_ids)} detached job(s) ended in lost state (runner vanished or stale)",
                "evidence": lost_evidence,
            }
        )

    if stalled_ids:
        findings.append(
            {
                "id": _fingerprint("stall_detected", "|".join(sorted(stalled_ids))),
                "severity": "high",
                "category": "stall_detected",
                "count": len(stalled_ids),
                "summary": f"{len(stalled_ids)} job(s) recorded SolidWorks stall file(s)",
                "evidence": stall_evidence,
            }
        )

    if orphaned_ids:
        findings.append(
            {
                "id": _fingerprint("orphaned_submission", "|".join(sorted(orphaned_ids))),
                "severity": "medium",
                "category": "orphaned_submission",
                "count": len(orphaned_ids),
                "summary": f"{len(orphaned_ids)} submitted job(s) never started after {int(ORPHAN_GRACE_S)}s",
                "evidence": orphaned_evidence,
            }
        )

    for reg in regressions:
        findings.append(
            {
                "id": _fingerprint("duration_regression", f"{reg['script']}|{reg['p50_s']}"),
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

    if forced_lease_ids:
        findings.append(
            {
                "id": _fingerprint("lease_forced_release", "|".join(sorted(forced_lease_ids))),
                "severity": "medium",
                "category": "lease_forced_release",
                "count": lease_stats["forced_releases"],
                "summary": f"{lease_stats['forced_releases']} VM lease(s) required forced release",
                "evidence": forced_lease_ev,
            }
        )

    if pruned_lease_ids:
        findings.append(
            {
                "id": _fingerprint("lease_expired", "|".join(sorted(pruned_lease_ids))),
                "severity": "low",
                "category": "lease_expired",
                "count": lease_stats["pruned_expired"],
                "summary": f"{lease_stats['pruned_expired']} VM lease(s) expired/pruned without clean release",
                "evidence": pruned_lease_ev,
            }
        )

    corrupt_total = len(window_ev_malformed) + len(window_lease_malformed) + len(new_corrupt_manifests)
    if corrupt_total > 0:
        findings.append(
            {
                "id": _fingerprint(
                    "log_corruption",
                    f"{window_ev_malformed[:5]}|{window_lease_malformed[:5]}|{new_corrupt_manifests[:5]}",
                ),
                "severity": "low",
                "category": "log_corruption",
                "count": corrupt_total,
                "summary": (
                    f"Malformed telemetry detected: {len(window_ev_malformed)} event line(s), "
                    f"{len(window_lease_malformed)} lease line(s), {len(new_corrupt_manifests)} manifest(s)"
                ),
                "evidence": [
                    {
                        "events_malformed_lines": window_ev_malformed[:10],
                        "lease_malformed_lines": window_lease_malformed[:10],
                        "corrupt_manifests": new_corrupt_manifests[:5],
                    }
                ],
            }
        )

    finished_total = len(succeeded_ids | failed_ids | cancelled_ids | lost_ids)
    jobs_summary = {
        "submitted": len(submitted_ids),
        "started": len(started_ids),
        "finished": finished_total,
        "succeeded": len(succeeded_ids),
        "failed": len(failed_ids),
        "cancelled": len(cancelled_ids),
        "lost": len(lost_ids),
        "orphaned": len(orphaned_ids),
        "stalls": len(stalled_ids),
        "cancel_requests": len(cancel_requested_ids),
    }

    actionable = len(findings) > 0
    new_activity = bool(
        actionable
        or window_events
        or lease_events_window
        or manifest_transitions > 0
        or corrupt_total > 0
        or (runs_log_summary and runs_log_summary["jobs"] > 0)
    )

    next_state = {
        "cursors": {
            "events": events_cursor,
            "leases": leases_cursor,
        },
        "prior_fault_kinds": next_prior_fault_kinds,
        "baseline_durations": next_baseline_durations,
        "pending_submissions": _prune_ts_map(pending_submissions, retention_cutoff),
        "terminal_jobs": _prune_ts_map(next_terminal_jobs, retention_cutoff),
        "manifest_states": _prune_ts_map(next_manifest_states, retention_cutoff),
        "corrupt_manifests": next_corrupt_mfs,
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "source": "local_logs",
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
        "actionable": actionable,
        "jobs": jobs_summary,
        "leases": lease_stats,
        "durations": duration_stats,
        "runs_log": runs_log_summary,
        "findings": findings,
        "cursors": next_state["cursors"],
        "_next_state": next_state,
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
        summary = sanitize_text(str(f.get("summary") or ""), 200)
        lines.append(f"    [{f['severity'].upper():6}] ({f['category']}) {summary}")
    return "\n".join(lines)
