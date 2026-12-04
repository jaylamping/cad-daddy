"""Watermark-fenced daily impartial log auditor for cad-daddy.

Reads ONLY logs generated since the last completed audit from host-side ~/.cad-daddy/logs
and ~/.cad-daddy/vm-leases (ZERO VM wakeups, ZERO subprocesses). Exits cleanly when quiet,
and emits a sanitized, evidence-backed markdown brief for an impartial draft PR when real
regressions or failures pile up. Never auto-merges or pushes code. Stdlib only.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_PC_DIR = Path(__file__).resolve().parent
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))

import friction  # noqa: E402

SCHEMA_VERSION = 1
DEFAULT_WATERMARK_NAME = ".audit_watermark.json"
LOCK_STALE_S = 30.0


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sanitize_md(text: str, max_len: int = 240) -> str:
    """Neutralize markdown control sequences (e.g. triple backticks, newlines) in untrusted log text."""
    s = (text or "").replace("\r", " ").replace("\n", " ").replace("```", "` ` `")
    return " ".join(s.split())[:max_len]


def _assert_not_symlink_path(path: Path) -> None:
    cur = path
    # Check path itself and immediate parent so symlinks cannot redirect watermark writes.
    if cur.is_symlink() or cur.parent.is_symlink():
        raise ValueError(f"Refusing symlinked watermark path: {path}")


@contextmanager
def _watermark_lock(watermark_path: Path, timeout_s: float = 5.0) -> Iterator[None]:
    _assert_not_symlink_path(watermark_path)
    watermark_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = watermark_path.with_name(watermark_path.name + ".lock")
    token = f"{os.getpid()}:{secrets.token_hex(8)}"
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{token}\n{time.time():.3f}\n".encode("utf-8"))
            finally:
                os.close(fd)
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > LOCK_STALE_S:
                try:
                    lines = lock_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                    stale_tok = lines[0] if lines else ""
                    cur = lock_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                    if (cur[:1] == [stale_tok] or not stale_tok) and lock_path.exists():
                        lock_path.unlink()
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for audit watermark lock {lock_path}")
            time.sleep(0.02)
    try:
        yield
    finally:
        try:
            lines = lock_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if lines and lines[0] == token:
                lock_path.unlink()
        except OSError:
            pass


def _read_watermark(path: Path) -> dict[str, Any]:
    _assert_not_symlink_path(path)
    if not path.exists() or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_watermark_atomic(path: Path, data: dict[str, Any]) -> None:
    _assert_not_symlink_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for attempt in range(4):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 3:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            time.sleep(0.05 * (attempt + 1))


def _resolve_start_offset(file_path: Path, root: Path, saved_cursor: dict[str, Any] | None) -> int:
    """Use saved byte offset only if inode matches and file has not shrunk (handles log rotation)."""
    if not saved_cursor or not friction._safe_regular_file(file_path, root):
        return 0
    try:
        st = file_path.stat()
    except OSError:
        return 0
    saved_inode = int(saved_cursor.get("inode") or 0)
    saved_offset = int(saved_cursor.get("offset") or 0)
    if saved_offset <= 0:
        return 0
    cur_inode = int(getattr(st, "st_ino", 0))
    if saved_inode and cur_inode and saved_inode != cur_inode:
        return 0
    if st.st_size < saved_offset:
        return 0
    return saved_offset


def render_audit_brief(audit: dict[str, Any]) -> str:
    """Render a ready-to-file markdown PR/issue brief from an audit result."""
    w = audit["window"]
    j = audit["jobs"]
    l = audit["leases"]
    findings = audit.get("findings") or []
    shas = ", ".join(f"`{_sanitize_md(s, 40)}`" for s in audit.get("cad_daddy_shas") or []) or "_none recorded_"

    lines = [
        f"# Daily CAD Infrastructure Audit ({w['since_iso']} -> {w['until_iso']})",
        "",
        "> Generated read-only from host logs (zero VM wakeups). Review findings impartially; never auto-merge.",
        "",
        "## Telemetry Summary",
        f"- **Logs dir:** `{_sanitize_md(audit['logs_dir'], 160)}`",
        f"- **cad-daddy SHA(s):** {shas}",
        f"- **Jobs:** {j['submitted']} submitted, {j['finished']} finished "
        f"({j['succeeded']} succeeded, {j['failed']} failed, {j['cancelled']} cancelled, "
        f"{j['lost']} lost, {j['orphaned']} orphaned, {j['stalls']} stalls)",
        f"- **VM Leases:** {l['acquires']} acquired, {l['releases']} released "
        f"({l['forced_releases']} forced, {l['pruned_expired']} expired)",
        "",
    ]

    if not findings:
        lines.append("## Findings")
        lines.append("No actionable friction or regressions detected since the last audit.")
        return "\n".join(lines) + "\n"

    lines.append(f"## Actionable Findings ({len(findings)})")
    for idx, f in enumerate(findings, 1):
        lines.append("")
        lines.append(
            f"### {idx}. [{f['severity'].upper()}] `{_sanitize_md(f['category'], 40)}` — "
            f"{_sanitize_md(f['summary'], 180)}"
        )
        lines.append(f"- **Fingerprint:** `{f['id']}` (count: {f['count']})")
        if f.get("example"):
            lines.append(f"- **Sample error:** `{_sanitize_md(str(f['example']), 220)}`")
        if f.get("scripts"):
            scripts_md = ", ".join(f"`{_sanitize_md(s, 80)}`" for s in f["scripts"])
            lines.append(f"- **Scripts:** {scripts_md}")
        evidence = f.get("evidence") or []
        if evidence:
            lines.append("- **Evidence:**")
            for ev in evidence[:5]:
                parts = []
                for k in ("job_id", "event_line", "lease_id", "lease_history_line", "script", "exit_code", "cad_daddy_sha"):
                    if ev.get(k) not in (None, "", []):
                        parts.append(f"{k}=`{_sanitize_md(str(ev[k]), 80)}`")
                if ev.get("stall_files"):
                    sf = ", ".join(_sanitize_md(str(x), 80) for x in ev["stall_files"][:3])
                    parts.append(f"stall_files=`{sf}`")
                if ev.get("ratio") is not None:
                    parts.append(
                        f"p50=`{ev.get('p50_s')}s` baseline=`{ev.get('baseline_p50_s')}s` ratio=`{ev.get('ratio')}x`"
                    )
                if not parts:
                    parts.append(_sanitize_md(json.dumps(ev, sort_keys=True), 160))
                lines.append("  - " + ", ".join(parts))

    lines.extend(
        [
            "",
            "## Suggested Impartial Audit Checklist",
            "- [ ] Verify whether each finding is a real infrastructure bug vs expected caller error.",
            "- [ ] Reproduce with a fast local unit test (do not wake the CAD VM unless strictly required).",
            "- [ ] Open a focused **draft PR** with regression test coverage — leave human review & merge to the maintainer.",
            "",
        ]
    )
    return "\n".join(lines)


def run_daily_audit(
    *,
    logs_dir: Path,
    leases_dir: Path | None = None,
    runs_roots: list[Path] | None = None,
    watermark_file: Path | None = None,
    since_hours: float = friction.DEFAULT_SINCE_HOURS,
    dry_run: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Run an incremental log audit since the last watermark (or since_hours on first run)."""
    wm_path = watermark_file if watermark_file is not None else (logs_dir / DEFAULT_WATERMARK_NAME)
    t_now = time.time() if now is None else float(now)

    with _watermark_lock(wm_path):
        prev = _read_watermark(wm_path)
        prev_ts = prev.get("last_audit_ts")
        if isinstance(prev_ts, (int, float)) and prev_ts > 0 and prev_ts <= t_now + 60.0:
            since_ts = float(prev_ts)
            first_run = False
        else:
            since_ts = t_now - max(0.0, float(since_hours)) * 3600.0
            first_run = True

        events_offset = _resolve_start_offset(
            logs_dir / "events.jsonl", logs_dir, prev.get("cursors", {}).get("events") if isinstance(prev.get("cursors"), dict) else None
        )
        leases_offset = (
            _resolve_start_offset(
                leases_dir / "lease-history.jsonl",
                leases_dir,
                prev.get("cursors", {}).get("leases") if isinstance(prev.get("cursors"), dict) else None,
            )
            if leases_dir is not None
            else 0
        )

        report = friction.analyze_friction(
            logs_dir=logs_dir,
            leases_dir=leases_dir,
            runs_roots=runs_roots,
            since_ts=since_ts,
            until_ts=t_now,
            events_start_offset=events_offset,
            leases_start_offset=leases_offset,
        )

        out = {
            **report,
            "watermark_file": str(wm_path),
            "first_run": first_run,
            "dry_run": bool(dry_run),
            "watermark_advanced": False,
        }
        out["brief_markdown"] = render_audit_brief(out)

        if not dry_run:
            new_wm = {
                "schema_version": SCHEMA_VERSION,
                "last_audit_ts": round(t_now, 3),
                "last_audit_iso": _iso_utc(t_now),
                "cursors": report["cursors"],
                "last_actionable": bool(report["actionable"]),
                "last_finding_ids": [f["id"] for f in report.get("findings", [])],
            }
            _write_watermark_atomic(wm_path, new_wm)
            out["watermark_advanced"] = True

        return out
