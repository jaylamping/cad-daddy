"""Detached guest/local job runner for cad-daddy.

Launched detached inside a Windows CAD VM (logged-in session, never Session 0) or natively on Windows/POSIX:
  python pc/job_runner.py --job-dir <path> --logs-dir <path>

Responsibilities:
  - Reads & immediately deletes ephemeral `.lease_token` (or CAD_VM_LEASE_TOKEN env var).
  - Validates script path (defense in depth: never starts with '-', must end in .py).
  - Checks cancel.req before launch so cancelled queued jobs never start SolidWorks.
  - Exposes CAD_CANCEL_FILE for cooperative cancellation, runs child in its own process group,
    and waits for confirmed exit before marking `cancelled` (with Windows SolidWorks cleanup on forced kill).
  - Beats BOTH job manifest heartbeat and VM lease heartbeat while running.
  - Captures new stall_*.txt snapshots (including claims dir) and emits final structured events to events.jsonl.
"""

from __future__ import annotations

import argparse
import math
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_PC_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PC_DIR.parent
_SW_DIR = _REPO_ROOT / "solidworks"
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))

from config import (  # noqa: E402
    claims_dir_from_config,
    load_config,
    logs_dir_from_config,
    scratch_dir_from_config,
    vm_leases_dir_from_config,
)
from jobs import append_event, read_job, update_job, validate_script_path  # noqa: E402
import vm  # noqa: E402


def _default_cad_daddy_root(repo_root: Path | None = None) -> str | None:
    """Return the running cad-daddy checkout root when checkout markers are readable, else None."""
    root = _REPO_ROOT if repo_root is None else repo_root
    try:
        if (root / "solidworks" / "sw_instance.py").is_file() and (root / "cad_daddy.toml").is_file():
            return str(root)
    except OSError:
        return None
    return None


def _consume_lease_token(job_dir: Path) -> str:
    tok_file = job_dir / ".lease_token"
    if tok_file.is_file():
        try:
            tok = tok_file.read_text(encoding="utf-8").strip()
        finally:
            try:
                tok_file.unlink()
            except OSError:
                pass
        if tok:
            return tok
    return os.environ.get("CAD_VM_LEASE_TOKEN", "").strip()


def _collect_stalls(search_dirs: list[Path], since_ts: float, dest_dir: Path) -> list[str]:
    copied: list[str] = []
    seen: set[Path] = set()
    for folder in search_dirs:
        if not folder or not folder.is_dir():
            continue
        for f in folder.glob("stall_*.txt"):
            try:
                rp = f.resolve()
                if rp in seen or f.stat().st_mtime < since_ts - 2.0:
                    continue
                seen.add(rp)
                stalls_out = dest_dir / "stalls"
                stalls_out.mkdir(parents=True, exist_ok=True)
                target = stalls_out / f.name
                shutil.copy2(f, target)
                copied.append(f.name)
            except OSError:
                continue
    return copied


def _last_error_line(stderr_path: Path) -> str:
    if not stderr_path.is_file():
        return ""
    try:
        lines = [ln.strip() for ln in stderr_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        return lines[-1][:400] if lines else ""
    except OSError:
        return ""


def _safe_update(logs_dir: Path, job_id: str, **fields: object) -> None:
    try:
        update_job(logs_dir, job_id, **fields)
    except Exception:
        pass


MAX_CANCEL_CLEANUP_WAIT_S = 60.0


def _open_exclusive_cleanup_log(
    base_dir: Path | None = None,
    *,
    fallback_dir: Path | None = None,
) -> tuple[Path | None, object | None]:
    """Create a fresh runner-owned cleanup log exclusively (no symlink follow, append-safe)."""
    candidates: list[Path] = []
    if base_dir is not None:
        candidates.append(base_dir)
    if fallback_dir is not None and fallback_dir not in candidates:
        candidates.append(fallback_dir)
    if not candidates:
        try:
            candidates.append(Path(tempfile.gettempdir()))
        except OSError:
            return None, None

    open_flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_APPEND | getattr(os, "O_BINARY", 0)
    for root in candidates:
        try:
            if root.is_symlink() or not root.is_dir():
                continue
        except OSError:
            continue
        for _ in range(8):
            candidate = root / f"cad_cancel_cleanup_{os.getpid()}_{secrets.token_hex(8)}.log"
            try:
                fd = os.open(candidate, open_flags, 0o600)
            except FileExistsError:
                continue
            except OSError:
                break
            try:
                return candidate, os.fdopen(fd, "w+b")
            except OSError:
                try:
                    os.close(fd)
                except OSError:
                    pass
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    pass
                break
    return None, None


def _read_open_cleanup_snippet(log_f: object | None) -> str:
    if log_f is None:
        return ""
    try:
        log_f.flush()  # type: ignore[attr-defined]
        log_f.seek(0)  # type: ignore[attr-defined]
        raw = log_f.read(4096)  # type: ignore[attr-defined]
        return raw.decode("utf-8", errors="replace").strip()[:300]
    except OSError:
        return ""


def _cancel_cleanup_wait_s(wait_s: float | None = None) -> float:
    default_wait = 5.0
    raw: object = os.environ.get("CAD_CANCEL_CLEANUP_WAIT_S", str(default_wait)) if wait_s is None else wait_s
    try:
        parsed = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default_wait
    if not math.isfinite(parsed) or parsed < 0.0:
        return default_wait
    return min(parsed, MAX_CANCEL_CLEANUP_WAIT_S)


def _cleanup_orphaned_cad_after_force_kill(
    logs_dir: Path,
    job_id: str,
    *,
    wait_s: float | None = None,
    cleanup_log_dir: Path | None = None,
    _is_nt: bool | None = None,
    _use_win_flags: bool | None = None,
) -> None:
    """On Windows, clean up any dead/half-closed SolidWorks instance left behind after a forced kill.

    ``sw_kill.py --dead --skip-live-owners`` watches zombie instances for 20 s and orphan instances for
    300 s before ending them while protecting unrelated live sessions. Spawn it requesting
    ``CREATE_BREAKAWAY_FROM_JOB`` (falling back to ``CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP``)
    and wait only a bounded grace window (<= 60 s) so quick cleanups report inline while long watches
    continue in the background and emit ``cad_cancel_cleanup_finished`` upon exit.
    """
    is_nt = os.name == "nt" if _is_nt is None else _is_nt
    if not is_nt:
        return
    sw_kill = _SW_DIR / "sw_kill.py"
    if not sw_kill.is_file():
        return
    grace_s = _cancel_cleanup_wait_s(wait_s)
    cmd = [
        _windows_console_python(sys.executable, _is_nt=is_nt),
        "-u",
        str(sw_kill),
        "--dead",
        "--skip-live-owners",
        "--job-id",
        str(job_id),
        "--logs-dir",
        str(logs_dir),
    ]
    use_flags = is_nt if _use_win_flags is None else _use_win_flags
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    new_pg = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    flags = no_win | new_pg
    popen_kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if cleanup_log_dir is not None:
        cleanup_log, log_f = _open_exclusive_cleanup_log(cleanup_log_dir)
    else:
        job_log_dir = logs_dir / "jobs" / str(job_id)
        temp_fallback: Path | None = None
        try:
            temp_fallback = Path(tempfile.gettempdir())
        except OSError:
            temp_fallback = None
        cleanup_log, log_f = _open_exclusive_cleanup_log(job_log_dir, fallback_dir=temp_fallback)
    keep_log = False
    try:
        out_stream = log_f if log_f is not None else subprocess.DEVNULL
        err_stream = subprocess.STDOUT if log_f is not None else subprocess.DEVNULL
        broke_away = True
        cleanup_started_at = round(time.time(), 3)
        if use_flags:
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=out_stream,
                    stderr=err_stream,
                    creationflags=flags | breakaway,
                    **popen_kwargs,
                )
            except OSError:
                broke_away = False
                proc = subprocess.Popen(
                    cmd,
                    stdout=out_stream,
                    stderr=err_stream,
                    creationflags=flags,
                    **popen_kwargs,
                )
        else:
            broke_away = False
            proc = subprocess.Popen(
                cmd,
                stdout=out_stream,
                stderr=err_stream,
                start_new_session=True,
                **popen_kwargs,
            )

        try:
            rc = proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            keep_log = cleanup_log is not None
            # Do not seek/read log_f while the child is still alive: on Windows the duplicated
            # handle shares a file pointer with the child's stdout/stderr.
            append_event(
                logs_dir,
                "cad_cancel_cleanup",
                {
                    "job_id": job_id,
                    "still_running": True,
                    "detached": True,
                    "breakaway_requested": broke_away,
                    "job_breakaway": broke_away,
                    "cleanup_pid": int(proc.pid),
                    "cleanup_started_at": cleanup_started_at,
                    "log": str(cleanup_log) if cleanup_log is not None else "",
                    "output": "",
                },
            )
            return

        append_event(
            logs_dir,
            "cad_cancel_cleanup",
            {
                "job_id": job_id,
                "rc": int(rc),
                "still_running": False,
                "detached": False,
                "breakaway_requested": broke_away,
                "job_breakaway": broke_away,
                "cleanup_pid": int(proc.pid),
                "cleanup_started_at": cleanup_started_at,
                "output": _read_open_cleanup_snippet(log_f),
            },
        )
    except Exception as exc:
        append_event(logs_dir, "cad_cancel_cleanup_error", {"job_id": job_id, "error": str(exc)})
    finally:
        if log_f is not None:
            try:
                log_f.close()  # type: ignore[attr-defined]
            except OSError:
                pass
        if not keep_log and cleanup_log is not None:
            try:
                cleanup_log.unlink(missing_ok=True)
            except OSError:
                pass


def _kill_windows_tree(pid: int) -> None:
    """Terminate a Windows process and all descendants (required when CREATE_NO_WINDOW prevents CTRL_BREAK_EVENT)."""
    survivor_pids: list[int] = [int(pid)]
    try:
        import psutil

        root = psutil.Process(pid)
        targets = root.children(recursive=True) + [root]
        for p in targets:
            try:
                p.kill()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(targets, timeout=5.0)
        if not alive:
            return
        survivor_pids = list(dict.fromkeys([int(p.pid) for p in alive] + [int(pid)]))
    except Exception:
        pass
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    for target_pid in survivor_pids:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(target_pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                check=False,
                creationflags=no_win,
            )
        except Exception:
            pass


def _claim_runner_slot(job_dir: Path) -> bool:
    """Atomically claim exclusive execution for job_dir so a fallback launch can never double-run a job."""
    lock = job_dir / ".runner.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    try:
        os.write(fd, f"{os.getpid()}\n{time.time():.3f}\n".encode("utf-8"))
    finally:
        os.close(fd)
    return True


def _write_pid_atomic(path: Path, pid: int) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(f"{int(pid)}\n", encoding="utf-8")
    os.replace(tmp, path)


def _terminate_child_gracefully(proc: subprocess.Popen[bytes], grace_s: float) -> tuple[bool, bool]:
    """Send process-group break/TERM, wait grace_s, escalate to kill if needed.

    Returns (exited, forced_kill).
    """
    forced = False
    try:
        if os.name == "nt":
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            except Exception:
                _kill_windows_tree(proc.pid)
                proc.terminate()
                forced = True
        else:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                return True, False
            except PermissionError:
                proc.terminate()
    except OSError:
        pass

    deadline = time.monotonic() + max(0.2, grace_s)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return True, forced
        time.sleep(0.05)

    # Still alive after grace window: escalate to hard kill and confirm exit.
    forced = True
    try:
        if os.name == "nt":
            _kill_windows_tree(proc.pid)
            proc.kill()
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                return True, forced
            except PermissionError:
                proc.kill()
        proc.wait(timeout=5.0)
    except Exception:
        pass
    return proc.poll() is not None, forced


def run_job(job_dir: Path, logs_dir: Path, *, allowed_roots: list[Path] | None = None) -> int:
    if not _claim_runner_slot(job_dir):
        return 0
    try:
        _write_pid_atomic(job_dir / "runner_detach.pid", os.getpid())
    except OSError:
        pass
    cfg = load_config()
    job_id = job_dir.name
    mf = read_job(logs_dir, job_id, reconcile_lost=False)
    if mf is None:
        raise SystemExit(f"Manifest not found for job {job_id!r} in {logs_dir}")

    lease_token = _consume_lease_token(job_dir)
    lease_id = str(mf.get("lease_id") or "")
    leases_dir = Path(mf["leases_dir"]) if mf.get("leases_dir") else vm_leases_dir_from_config(cfg)
    scratch = scratch_dir_from_config(cfg) / job_id
    scratch.mkdir(parents=True, exist_ok=True)

    heartbeat_s = float(os.environ.get("CAD_JOB_HEARTBEAT_S", "60.0"))
    cancel_grace_s = float(os.environ.get("CAD_CANCEL_GRACE_S", "2.0"))
    poll_s = min(0.25, max(0.02, heartbeat_s / 4.0))
    cancel_path = job_dir / "cancel.req"

    started_at = time.time()
    # Check cancellation BEFORE launching the child script/SolidWorks.
    if cancel_path.exists():
        _safe_update(
            logs_dir,
            job_id,
            status="cancelled",
            runner_pid=os.getpid(),
            started_at=round(started_at, 3),
            heartbeat_at=round(started_at, 3),
            finished_at=round(started_at, 3),
            duration_s=0.0,
            exit_code=-15,
            error="cancelled before launch",
        )
        append_event(logs_dir, "job_cancelled", {"job_id": job_id, "stage": "pre_launch"}, now=started_at)
        return 1

    try:
        from config import allowed_script_roots_from_config  # noqa: E402
        roots = [Path(r).expanduser().resolve() for r in allowed_roots] if allowed_roots else allowed_script_roots_from_config(cfg)
        script = validate_script_path(
            str(mf["script"]),
            cwd=str(mf.get("cwd") or ""),
            allowed_roots=roots,
        )
    except ValueError as exc:
        _safe_update(
            logs_dir,
            job_id,
            status="failed",
            runner_pid=os.getpid(),
            started_at=round(started_at, 3),
            heartbeat_at=round(started_at, 3),
            finished_at=round(started_at, 3),
            duration_s=0.0,
            exit_code=2,
            error=str(exc),
        )
        append_event(logs_dir, "job_failed", {"job_id": job_id, "error": str(exc)}, now=started_at)
        return 2

    _safe_update(
        logs_dir,
        job_id,
        status="running",
        runner_pid=os.getpid(),
        scratch_dir=str(scratch),
        started_at=round(started_at, 3),
        heartbeat_at=round(started_at, 3),
    )
    append_event(
        logs_dir,
        "job_started",
        {
            "job_id": job_id,
            "runner_pid": os.getpid(),
            "script": script,
            "lease_id": lease_id,
            "thread_id": mf.get("thread_id", ""),
        },
        now=started_at,
    )

    args = [str(a) for a in (mf.get("args") or [])]
    cwd = str(mf.get("cwd") or "") or None
    cmd = [_windows_console_python(sys.executable), "-u", script, *args]

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["CAD_JOB_ID"] = job_id
    env["CAD_JOB_DIR"] = str(job_dir)
    env["CAD_LOGS_DIR"] = str(logs_dir)
    env["CAD_SCRATCH_DIR"] = str(scratch)
    env["CAD_CANCEL_FILE"] = str(cancel_path)
    if not env.get("CAD_DADDY_ROOT", "").strip():
        default_root = _default_cad_daddy_root()
        if default_root:
            env["CAD_DADDY_ROOT"] = default_root
    env.pop("CAD_VM_LEASE_TOKEN", None)

    stdout_path = job_dir / "stdout.log"
    stderr_path = job_dir / "stderr.log"

    cancelled = False
    cancel_exited = True
    forced_kill = False
    exit_code = 1
    error_msg = ""
    last_beat = started_at

    popen_kwargs: dict[str, object] = {"cwd": cwd, "env": env}
    if os.name == "nt":
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | no_win
    else:
        popen_kwargs["start_new_session"] = True

    with open(stdout_path, "w", encoding="utf-8", errors="replace") as out_f, open(
        stderr_path, "w", encoding="utf-8", errors="replace"
    ) as err_f:
        try:
            proc = subprocess.Popen(cmd, stdout=out_f, stderr=err_f, **popen_kwargs)
        except Exception as exc:
            error_msg = f"runner failed to start script: {exc}"
            err_f.write(error_msg + "\n")
            proc = None

        if proc is not None:
            _safe_update(logs_dir, job_id, child_pid=proc.pid)
            while True:
                rc = proc.poll()
                if rc is not None:
                    exit_code = int(rc)
                    break

                if cancel_path.exists() and not cancelled:
                    cancelled = True
                    cancel_exited, forced_kill = _terminate_child_gracefully(proc, grace_s=cancel_grace_s)
                    exit_code = int(proc.returncode if proc.returncode is not None else -15)
                    if forced_kill:
                        _cleanup_orphaned_cad_after_force_kill(logs_dir, job_id)
                    break

                now = time.time()
                if now - last_beat >= heartbeat_s:
                    last_beat = now
                    _safe_update(logs_dir, job_id, heartbeat_at=round(now, 3))
                    if lease_id and lease_token:
                        try:
                            vm.beat_lease(
                                leases_dir,
                                lease_id,
                                owner_token=lease_token,
                                task=f"job:{job_id}",
                                allow_during_drain=True,
                            )
                        except BaseException as exc:
                            append_event(
                                logs_dir,
                                "lease_beat_warning",
                                {"job_id": job_id, "lease_id": lease_id, "error": str(exc)},
                                now=now,
                            )
                time.sleep(poll_s)

    finished_at = time.time()
    duration_s = round(max(0.0, finished_at - started_at), 2)
    if cancelled:
        status = "cancelled" if cancel_exited else "failed"
        if not cancel_exited:
            error_msg = "cancellation requested but child process did not exit cleanly"
    else:
        status = "succeeded" if (proc is not None and exit_code == 0) else "failed"
    if status == "failed" and not error_msg:
        error_msg = _last_error_line(stderr_path)

    search_dirs = [scratch, Path(script).parent, claims_dir_from_config(cfg)]
    if cwd:
        search_dirs.append(Path(cwd))
    stall_files = _collect_stalls(search_dirs, started_at, job_dir)

    _safe_update(
        logs_dir,
        job_id,
        status=status,
        exit_code=exit_code,
        heartbeat_at=round(finished_at, 3),
        finished_at=round(finished_at, 3),
        duration_s=duration_s,
        error=error_msg,
        stall_files=stall_files,
    )
    event_name = "job_cancelled" if status == "cancelled" else ("job_finished" if status == "succeeded" else "job_failed")
    append_event(
        logs_dir,
        event_name,
        {
            "job_id": job_id,
            "status": status,
            "exit_code": exit_code,
            "duration_s": duration_s,
            "script": script,
            "lease_id": lease_id,
            "thread_id": mf.get("thread_id", ""),
            "harness": mf.get("harness", ""),
            "model": mf.get("model", ""),
            "stall_files": stall_files,
            "error": error_msg,
        },
        now=finished_at,
    )
    return 0 if status == "succeeded" else (exit_code or 1)


def _windows_console_python(exe: str, *, _is_nt: bool | None = None) -> str:
    """Resolve python.exe beside pythonw.exe on Windows so child scripts have standard stdio under CREATE_NO_WINDOW."""
    if not (os.name == "nt" if _is_nt is None else _is_nt):
        return exe
    p = Path(exe)
    if p.name.lower() == "pythonw.exe":
        py = p.with_name("python.exe")
        if py.is_file():
            return str(py)
    return exe


def _windows_python_for_detached(exe: str, *, _is_nt: bool | None = None) -> str:
    """Prefer pythonw.exe next to python.exe on Windows so detached runners never allocate a console window."""
    if not (os.name == "nt" if _is_nt is None else _is_nt):
        return exe
    p = Path(exe)
    if p.name.lower() == "python.exe":
        pw = p.with_name("pythonw.exe")
        if pw.is_file():
            return str(pw)
    return exe


def spawn_detached(job_dir: Path, logs_dir: Path, *, allowed_roots: list[Path] | None = None) -> int:
    """Spawn a fresh job_runner.py detached from the caller's stdio/console/process group and return its PID."""
    cmd = [
        _windows_python_for_detached(sys.executable),
        str(Path(__file__).resolve()),
        "--job-dir",
        str(job_dir),
        "--logs-dir",
        str(logs_dir),
    ]
    for root in allowed_roots or ():
        cmd.extend(["--allowed-root", str(root)])
    boot_err = job_dir / "runner_boot.err"
    kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        flags = no_win | subprocess.CREATE_NEW_PROCESS_GROUP
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        with open(boot_err, "w", encoding="utf-8") as err_f:
            try:
                proc = subprocess.Popen(cmd, stderr=err_f, creationflags=flags | breakaway, **kwargs)
            except OSError:
                proc = subprocess.Popen(cmd, stderr=err_f, creationflags=flags, **kwargs)
    else:
        with open(boot_err, "w", encoding="utf-8") as err_f:
            proc = subprocess.Popen(cmd, stderr=err_f, start_new_session=True, **kwargs)
    return int(proc.pid)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Detached cad-daddy job runner")
    parser.add_argument("--job-dir", required=True, help="Path to job manifest directory")
    parser.add_argument("--logs-dir", default="", help="Override canonical logs directory")
    parser.add_argument(
        "--allowed-root",
        action="append",
        default=[],
        help="Host-validated allowed script root directory (repeatable)",
    )
    parser.add_argument("--detach", action="store_true", help="Spawn runner fully detached, print PID, and exit immediately")
    args = parser.parse_args(argv)
    jdir = Path(args.job_dir)
    ldir = Path(args.logs_dir) if args.logs_dir else (jdir.parent.parent if jdir.parent.name == "jobs" else logs_dir_from_config())
    roots = [Path(r) for r in args.allowed_root if str(r).strip()] or None
    if args.detach:
        pid = spawn_detached(jdir, ldir, allowed_roots=roots)
        # Only the winning runner inside run_job() publishes runner_detach.pid after claiming .runner.lock.
        if sys.stdout is not None:
            print(pid, flush=True)
        return 0
    return run_job(jdir, ldir, allowed_roots=roots)


if __name__ == "__main__":
    sys.exit(main())
