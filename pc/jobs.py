"""Shared detached job manifest store, scoped idempotent request index, and append-only events.jsonl sink.

Files live under ~/.cad-daddy/logs (macOS) <-> Z:\\.cad-daddy\\logs (Windows VM) so host tools and
daily log audits can inspect job outcomes, stderr, stalls, and telemetry without waking the VM.
Stdlib only; safe on both macOS/Linux and Windows.
"""

from __future__ import annotations

import hashlib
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
TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "lost"})
VALID_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MUTEX_STALE_S = 30.0
MAX_LOG_READ_BYTES = 256 * 1024  # 256 KiB per stream tail read


class RequestConflictError(ValueError):
    """Raised when an existing request_id is reused with a different owner or payload."""


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_job_id(job_id: str) -> str:
    if not VALID_JOB_ID.fullmatch(job_id):
        raise ValueError(f"Invalid job_id {job_id!r}: must match {VALID_JOB_ID.pattern}")
    return job_id


def validate_script_path(
    script: str,
    *,
    cwd: str = "",
    allowed_roots: list[Path] | None = None,
    share_drive: str = "Z:",
    host_home: Path | None = None,
) -> str:
    """Reject Python interpreter flags (-c/-m), non-.py scripts, and scripts outside allowed_roots.

    Relative scripts are resolved against `cwd` when provided (never against the server's own working dir),
    and Windows share paths (e.g. Z:\\...) on macOS/POSIX are mapped back under $HOME before allowlist checks.
    """
    raw = (script or "").strip()
    if not raw:
        raise ValueError("Script path must be non-empty.")
    if raw.startswith("-"):
        raise ValueError(f"Refusing script {raw!r}: interpreter options (leading '-') are not allowed.")
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError(f"Refusing script {raw!r}: contains invalid control characters.")
    if not raw.lower().endswith(".py"):
        raise ValueError(f"Refusing script {raw!r}: only .py script paths are allowed.")
    is_win_path = bool(re.match(r"^[A-Za-z]:[\\/]", raw) or raw.startswith("\\\\"))
    if allowed_roots:
        roots = [Path(r).expanduser().resolve() for r in allowed_roots]
        if os.name != "nt" and is_win_path:
            drive = share_drive.rstrip("\\/").lower()
            norm_win = raw.replace("/", "\\")
            if not norm_win.lower().startswith(drive + "\\"):
                raise ValueError(
                    f"Refusing guest Windows script {raw!r}: only scripts under share drive {share_drive}\\ "
                    f"mapping into allowed_script_roots are permitted."
                )
            rel_parts = [p for p in norm_win[len(drive) + 1:].split("\\") if p]
            home = Path.home() if host_home is None else host_home
            resolved = home.joinpath(*rel_parts).resolve()
            if not any(resolved == root or root in resolved.parents for root in roots):
                raise ValueError(
                    f"Refusing script {raw!r} (maps to {str(resolved)!r}): outside allowed script roots {[str(r) for r in roots]}."
                )
            return raw
        p = Path(raw).expanduser()
        if not p.is_absolute() and cwd:
            cwd_clean = cwd.strip()
            cwd_is_win = bool(re.match(r"^[A-Za-z]:[\\/]", cwd_clean) or cwd_clean.startswith("\\\\"))
            if os.name != "nt" and cwd_is_win:
                drive = share_drive.rstrip("\\/").lower()
                norm_cwd = cwd_clean.replace("/", "\\")
                if not norm_cwd.lower().startswith(drive + "\\"):
                    raise ValueError(f"Refusing relative script {raw!r} with non-share Windows cwd {cwd!r}.")
                rel_cwd = [seg for seg in norm_cwd[len(drive) + 1:].split("\\") if seg]
                base = (Path.home() if host_home is None else host_home).joinpath(*rel_cwd)
            else:
                base = Path(cwd_clean).expanduser()
            resolved = (base / p).resolve()
        else:
            resolved = p.resolve()
        if not any(resolved == root or root in resolved.parents for root in roots):
            raise ValueError(
                f"Refusing script {str(resolved)!r}: outside allowed script roots {[str(r) for r in roots]}."
            )
        return str(resolved)
    return raw


def compute_payload_hash(*, lease_id: str, script: str, args: list[str] | tuple[str, ...], cwd: str) -> str:
    canonical = json.dumps([lease_id, script, list(args), cwd], separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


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


@contextmanager
def _jobs_mutex(logs_dir: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Exclusive, owner-token-fenced mutex matching pc/vm.py::_lease_mutex."""
    root = jobs_root(logs_dir)
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".jobs.mutex"
    token = f"{os.getpid()}:{secrets.token_hex(8)}"
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{token}\n{time.time():.3f}\n".encode("utf-8"))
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
                    cur = lock.read_text(encoding="utf-8", errors="ignore").splitlines()
                    stale_tok = cur[0] if cur else ""
                    # Re-check content before removing so we never delete a freshly acquired lock
                    if lock.exists() and (lock.read_text(encoding="utf-8", errors="ignore").splitlines()[:1] == [stale_tok] or not stale_tok):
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
            lines = lock.read_text(encoding="utf-8", errors="ignore").splitlines()
            if lines and lines[0] == token:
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
    line = json.dumps(rec, sort_keys=True) + "\n"
    for attempt in range(3):
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            with open(events_file(logs_dir), "a", encoding="utf-8") as f:
                f.write(line)
            return
        except OSError:
            if attempt == 2:
                return
            time.sleep(0.03)


def to_guest_path(path: str, *, host_home: Path | str | None = None, share_drive: str = "Z:") -> str:
    """Translate a macOS/POSIX path under $HOME to a Windows VM share path; leave Windows/UNC paths unchanged."""
    raw = path.strip()
    if not raw:
        return ""
    if re.match(r"^[A-Za-z]:[\\/]", raw) or raw.startswith("\\\\"):
        return raw
    drive = share_drive.rstrip("\\/")
    if raw.startswith("/"):
        home_str = str(Path.home() if host_home is None else host_home).rstrip("/")
        norm = raw.rstrip("/")
        if norm == home_str:
            return f"{drive}\\"
        if norm.startswith(home_str + "/"):
            rel = norm[len(home_str) + 1 :]
            return f"{drive}\\" + rel.replace("/", "\\")
    p = Path(raw).expanduser()
    home = (Path.home() if host_home is None else Path(host_home)).resolve()
    try:
        rel_p = p.resolve().relative_to(home)
    except ValueError:
        return raw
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


def _pid_alive(pid: int | None) -> bool | None:
    if not pid or pid <= 0:
        return None
    if os.name == "nt":
        try:
            import psutil

            return psutil.pid_exists(int(pid))
        except Exception:
            return None
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def create_job(
    logs_dir: Path,
    *,
    script: str,
    args: list[str] | tuple[str, ...] = (),
    cwd: str = "",
    backend: str = "local",
    request_id: str = "",
    lease_id: str = "",
    leases_dir: str = "",
    thread_id: str = "",
    harness: str = "",
    model: str = "",
    profile: str = "",
    now: float | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create a queued job manifest atomically, enforcing scoped idempotent request_id.

    Returns (manifest, created_new). Raises RequestConflictError if request_id was already used for
    a different (lease_id, script, args, cwd). Allows retrying if a prior launch failed before starting.
    """
    req_id = request_id.strip()
    payload_hash = compute_payload_hash(lease_id=lease_id, script=script, args=args, cwd=cwd)
    with _jobs_mutex(logs_dir):
        t = time.time() if now is None else now
        req_index = _load_requests_index(logs_dir)
        if req_id and req_id in req_index:
            existing = read_job(logs_dir, req_index[req_id], now=t)
            if existing is not None:
                existing_hash = existing.get("payload_hash") or compute_payload_hash(
                    lease_id=str(existing.get("lease_id") or ""),
                    script=str(existing.get("script") or ""),
                    args=existing.get("args") or [],
                    cwd=str(existing.get("cwd") or ""),
                )
                if existing_hash != payload_hash:
                    raise RequestConflictError(
                        f"request_id {req_id!r} already exists for job {existing['job_id']} with different owner or payload."
                    )
                # Do not permanently cache a launch that failed before the runner even started
                if not (existing.get("status") == "failed" and existing.get("started_at") is None):
                    return existing, False

        stamp = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
        job_id = f"{stamp}-{secrets.token_hex(4)}"
        jdir = job_dir(logs_dir, job_id)
        jdir.mkdir(parents=True, exist_ok=True)

        manifest: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "job_id": job_id,
            "request_id": req_id,
            "payload_hash": payload_hash,
            "status": "queued",
            "cad_daddy_sha": git_sha(),
            "backend": backend,
            "script": script,
            "args": list(args),
            "cwd": cwd,
            "lease_id": lease_id,
            "leases_dir": leases_dir,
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


def read_job(
    logs_dir: Path,
    job_id: str,
    *,
    now: float | None = None,
    reconcile_lost: bool = True,
) -> dict[str, Any] | None:
    p = manifest_path(logs_dir, job_id)
    data: dict[str, Any] | None = None
    for attempt in range(4):
        if not p.is_file():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
                break
        except (OSError, ValueError):
            if attempt == 3:
                return None
            time.sleep(0.05 * (attempt + 1))
    if data is None:
        return None

    t = time.time() if now is None else now
    hb = data.get("heartbeat_at")
    age_s = round(max(0.0, t - float(hb)), 1) if isinstance(hb, (int, float)) else None
    if age_s is not None:
        data["heartbeat_age_s"] = age_s

    if reconcile_lost and data.get("status") in ("queued", "running"):
        stale_limit = float(os.environ.get("CAD_JOB_STALE_S", "300.0"))
        lost_reason = ""
        if age_s is not None and age_s > stale_limit:
            lost_reason = f"runner heartbeat stale ({age_s:.0f}s > {stale_limit:.0f}s)"
        elif (
            data.get("backend") == "local"
            and data.get("runner_pid")
            and age_s is not None
            and age_s > 2.0
            and _pid_alive(int(data["runner_pid"])) is False
        ):
            lost_reason = f"local runner pid {data['runner_pid']} exited unexpectedly"
        if lost_reason:
            try:
                updated, changed = update_job_if_nonterminal(
                    logs_dir,
                    job_id,
                    status="lost",
                    error=data.get("error") or lost_reason,
                    finished_at=round(t, 3),
                )
                if changed:
                    append_event(logs_dir, "job_lost", {"job_id": job_id, "reason": lost_reason}, now=t)
                return updated
            except Exception:
                pass
    return data


def update_job_if_nonterminal(logs_dir: Path, job_id: str, **fields: Any) -> tuple[dict[str, Any], bool]:
    """Atomically update a job manifest ONLY if its current status under _jobs_mutex is non-terminal."""
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            with _jobs_mutex(logs_dir):
                p = manifest_path(logs_dir, job_id)
                data = json.loads(p.read_text(encoding="utf-8"))
                if data.get("status") in TERMINAL_STATES:
                    return data, False
                data.update(fields)
                _write_json_atomic(p, data)
                return data, True
        except (OSError, ValueError, TimeoutError) as exc:
            last_err = exc
            if attempt == 3:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise RuntimeError(f"Failed to update job {job_id}: {last_err}")


def update_job(logs_dir: Path, job_id: str, **fields: Any) -> dict[str, Any]:
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            with _jobs_mutex(logs_dir):
                p = manifest_path(logs_dir, job_id)
                data = json.loads(p.read_text(encoding="utf-8"))
                data.update(fields)
                _write_json_atomic(p, data)
                return data
        except (OSError, ValueError, TimeoutError) as exc:
            last_err = exc
            if attempt == 3:
                raise
            time.sleep(0.05 * (attempt + 1))
    assert last_err is not None
    raise last_err


def list_jobs(logs_dir: Path, limit: int = 20) -> list[dict[str, Any]]:
    root = jobs_root(logs_dir)
    if not root.is_dir():
        return []
    # Sort job directories by name descending first (YYYYMMDD-HHMMSS-<hex>) so we only read the newest manifests.
    dirs = [e for e in root.iterdir() if e.is_dir() and not e.name.startswith(".")]
    dirs.sort(key=lambda d: d.name, reverse=True)
    items: list[dict[str, Any]] = []
    cap = max(1, min(limit, 200))
    for entry in dirs[: cap * 2]:
        mf = entry / "manifest.json"
        if not mf.is_file():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("job_id"):
                items.append(data)
        except (OSError, ValueError):
            continue
        if len(items) >= cap:
            break
    items.sort(key=lambda d: float(d.get("created_at") or 0.0), reverse=True)
    return items[:cap]


def _read_tail_bounded(path: Path, tail: int, max_bytes: int = MAX_LOG_READ_BYTES) -> tuple[list[str], int, bool]:
    if not path.is_file():
        return [], 0, False
    size = path.stat().st_size
    truncated = size > max_bytes
    with open(path, "rb") as f:
        if truncated:
            f.seek(size - max_bytes)
        raw = f.read().decode("utf-8", errors="replace")
    lines = raw.splitlines()
    if truncated and lines:
        lines = lines[1:]  # drop partial first line after mid-file seek
    return (lines[-tail:] if tail > 0 else lines), size, truncated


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

    result: dict[str, Any] = {"job_id": job_id}
    if stream in ("stdout", "combined"):
        out_lines, out_bytes, out_trunc = _read_tail_bounded(jdir / "stdout.log", tail)
        result["stdout"] = out_lines
        result["stdout_bytes"] = out_bytes
        if out_trunc:
            result["stdout_truncated"] = True
    if stream in ("stderr", "combined"):
        err_lines, err_bytes, err_trunc = _read_tail_bounded(jdir / "stderr.log", tail)
        result["stderr"] = err_lines
        result["stderr_bytes"] = err_bytes
        if err_trunc:
            result["stderr_truncated"] = True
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
    """Atomically create a 0600 short-lived token file that job_runner.py reads and immediately unlinks on startup."""
    p = job_dir(logs_dir, job_id) / ".lease_token"
    p.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_TRUNC | os.O_WRONLY
    fd = os.open(p, flags, 0o600)
    try:
        os.write(fd, token.strip().encode("utf-8"))
    finally:
        os.close(fd)
    return p
