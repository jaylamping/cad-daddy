"""Shared detached job manifest store, idempotent request index, and append-only events.jsonl sink.

Files live under ~/.cad-daddy/logs (macOS) <-> Z:\\.cad-daddy\\logs (joey-vm) so macOS tools and
daily log audits can inspect job outcomes, stderr, stalls, and telemetry without waking joey-vm.
Stdlib only; safe on both macOS and Windows.
"""

from __future__ import annotations

import json
import os
import re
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

from config import git_sha  # noqa: E402

SCHEMA_VERSION = 1
TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled"})
VALID_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MUTEX_STALE_S = 30.0


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_job_id(job_id: str) -> str:
    if not VALID_JOB_ID.fullmatch(job_id):
        raise ValueError(f"Invalid job_id {job_id!r}: must match {VALID_JOB_ID.pattern}")
    return job_id


def jobs_root(logs_dir: Path) -> Path:
    return logs_dir / "jobs"


def job_dir(logs_dir: Path, job_id: str) -> Path:
    validate_job_id(job_id)
    return jobs_root(logs_dir) / job_id


def manifest_path(logs_dir: Path, job_id: str) -> Path:
    return job_dir(logs_dir, job_id) / "manifest.json"


def events_file(logs_dir: Path) -> Path:
    return logs_dir / "events.jsonl"


def _requests_index_path(logs_dir: Path) -> Path:
    return jobs_root(logs_dir) / ".requests.json"


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def _jobs_mutex(logs_dir: Path, timeout_s: float = 10.0) -> Iterator[None]:
    root = jobs_root(logs_dir)
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".jobs.mutex"
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()}\n{time.time():.3f}\n".encode("utf-8"))
            finally:
                os.close(fd)
            break
        except FileExistsError:
            try:
                age = time.time() - lock.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > MUTEX_STALE_S:
                try:
                    lock.unlink()
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for job store mutex {lock}")
            time.sleep(0.02)
    try:
        yield
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def append_event(
    logs_dir: Path,
    event: str,
    payload: dict[str, Any],
    *,
    now: float | None = None,
) -> None:
    """Append one structured telemetry event to events.jsonl."""
    t = time.time() if now is None else now
    rec = {
        "schema_version": SCHEMA_VERSION,
        "ts": round(t, 3),
        "ts_iso": _iso_utc(t),
        "event": event,
        "cad_daddy_sha": git_sha(),
        **payload,
    }
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        with open(events_file(logs_dir), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
    except OSError:
        pass


def to_guest_path(path: str, *, host_home: Path | str | None = None, share_drive: str = "Z:") -> str:
    """Translate a macOS/POSIX path under $HOME to a joey-vm Windows Z:\\ path; leave Windows/UNC paths unchanged."""
    raw = path.strip()
    if not raw:
        return ""
    if re.match(r"^[A-Za-z]:[\\/]", raw) or raw.startswith("\\\\"):
        return raw
    if raw.startswith("/"):
        home_str = str(Path.home() if host_home is None else host_home).rstrip("/")
        norm = raw.rstrip("/")
        if norm == home_str:
            return f"{share_drive.rstrip(chr(92) + '/')}\\"
        if norm.startswith(home_str + "/"):
            rel = norm[len(home_str) + 1 :]
            drive = share_drive.rstrip("\\/")
            return f"{drive}\\" + rel.replace("/", "\\")
    p = Path(raw).expanduser()
    home = (Path.home() if host_home is None else Path(host_home)).resolve()
    try:
        rel_p = p.resolve().relative_to(home)
    except ValueError:
        return raw
    drive = share_drive.rstrip("\\/")
    return f"{drive}\\" + "\\".join(rel_p.parts) if rel_p.parts else f"{drive}\\"


def _load_requests_index(logs_dir: Path) -> dict[str, str]:
    p = _requests_index_path(logs_dir)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def create_job(
    logs_dir: Path,
    *,
    script: str,
    args: list[str] | tuple[str, ...] = (),
    cwd: str = "",
    backend: str = "local",
    request_id: str = "",
    lease_id: str = "",
    thread_id: str = "",
    harness: str = "",
    model: str = "",
    profile: str = "",
    now: float | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create a queued job manifest atomically, honoring idempotent request_id.

    Returns (manifest, created_new). If request_id was already seen, returns (existing_manifest, False).
    """
    req_id = request_id.strip()
    with _jobs_mutex(logs_dir):
        t = time.time() if now is None else now
        req_index = _load_requests_index(logs_dir)
        if req_id and req_id in req_index:
            existing = read_job(logs_dir, req_index[req_id])
            if existing is not None:
                return existing, False

        stamp = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
        job_id = f"{stamp}-{secrets.token_hex(4)}"
        jdir = job_dir(logs_dir, job_id)
        jdir.mkdir(parents=True, exist_ok=True)

        manifest: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "job_id": job_id,
            "request_id": req_id,
            "status": "queued",
            "cad_daddy_sha": git_sha(),
            "backend": backend,
            "script": script,
            "args": list(args),
            "cwd": cwd,
            "lease_id": lease_id,
            "thread_id": thread_id,
            "harness": harness,
            "model": model,
            "profile": profile,
            "runner_pid": None,
            "child_pid": None,
            "scratch_dir": "",
            "created_at": round(t, 3),
            "created_iso": _iso_utc(t),
            "started_at": None,
            "heartbeat_at": round(t, 3),
            "finished_at": None,
            "duration_s": None,
            "exit_code": None,
            "error": "",
            "stall_files": [],
        }
        _write_json_atomic(manifest_path(logs_dir, job_id), manifest)
        if req_id:
            req_index[req_id] = job_id
            _write_json_atomic(_requests_index_path(logs_dir), req_index)

    append_event(
        logs_dir,
        "job_submitted",
        {
            "job_id": job_id,
            "request_id": req_id,
            "backend": backend,
            "script": script,
            "lease_id": lease_id,
            "thread_id": thread_id,
            "harness": harness,
            "model": model,
        },
        now=t,
    )
    return manifest, True


def read_job(logs_dir: Path, job_id: str, *, now: float | None = None) -> dict[str, Any] | None:
    p = manifest_path(logs_dir, job_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
    except (OSError, ValueError):
        return None
    t = time.time() if now is None else now
    hb = data.get("heartbeat_at")
    if isinstance(hb, (int, float)):
        data["heartbeat_age_s"] = round(max(0.0, t - float(hb)), 1)
    return data


def update_job(logs_dir: Path, job_id: str, **fields: Any) -> dict[str, Any]:
    with _jobs_mutex(logs_dir):
        p = manifest_path(logs_dir, job_id)
        data = json.loads(p.read_text(encoding="utf-8"))
        data.update(fields)
        _write_json_atomic(p, data)
        return data


def list_jobs(logs_dir: Path, limit: int = 20) -> list[dict[str, Any]]:
    root = jobs_root(logs_dir)
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in root.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        mf = entry / "manifest.json"
        if not mf.is_file():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("job_id"):
                items.append(data)
        except (OSError, ValueError):
            continue
    items.sort(key=lambda d: float(d.get("created_at") or 0.0), reverse=True)
    return items[: max(1, limit)]


def read_job_logs(
    logs_dir: Path,
    job_id: str,
    *,
    stream: str = "combined",
    tail: int = 200,
) -> dict[str, Any]:
    jdir = job_dir(logs_dir, job_id)
    if not jdir.is_dir():
        raise FileNotFoundError(f"Unknown job_id {job_id!r}")

    def _read_tail(p: Path) -> tuple[list[str], int]:
        if not p.is_file():
            return [], 0
        raw = p.read_text(encoding="utf-8", errors="replace")
        lines = raw.splitlines()
        return (lines[-tail:] if tail > 0 else lines), p.stat().st_size

    out_lines, out_bytes = _read_tail(jdir / "stdout.log")
    err_lines, err_bytes = _read_tail(jdir / "stderr.log")
    result: dict[str, Any] = {
        "job_id": job_id,
        "stdout_bytes": out_bytes,
        "stderr_bytes": err_bytes,
    }
    if stream in ("stdout", "combined"):
        result["stdout"] = out_lines
    if stream in ("stderr", "combined"):
        result["stderr"] = err_lines
    return result


def request_cancel(logs_dir: Path, job_id: str, *, reason: str = "user requested") -> dict[str, Any]:
    jdir = job_dir(logs_dir, job_id)
    mf = read_job(logs_dir, job_id)
    if mf is None:
        raise FileNotFoundError(f"Unknown job_id {job_id!r}")
    if mf.get("status") in TERMINAL_STATES:
        return {"job_id": job_id, "already_terminal": True, "status": mf["status"]}
    _write_json_atomic(jdir / "cancel.req", {"requested_at": time.time(), "reason": reason})
    append_event(logs_dir, "job_cancel_requested", {"job_id": job_id, "reason": reason})
    return {"job_id": job_id, "cancel_requested": True, "status": mf.get("status")}


def write_ephemeral_lease_token(logs_dir: Path, job_id: str, token: str) -> Path:
    """Write a short-lived token file that job_runner.py reads and immediately unlinks on startup."""
    p = job_dir(logs_dir, job_id) / ".lease_token"
    p.write_text(token.strip(), encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    return p
