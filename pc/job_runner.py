"""Detached guest/local job runner for cad-daddy.

Launched detached inside joey-vm (logged-in Windows session, never Session 0) or natively on Windows/POSIX:
  python pc/job_runner.py --job-dir <path> --logs-dir <path>

Responsibilities:
  - Reads & immediately deletes ephemeral `.lease_token` (or CAD_VM_LEASE_TOKEN env var).
  - Creates fast local scratch dir (C:\\Temp\\cad-daddy\\jobs\\<job_id> on Windows) so SolidWorks scratch stays off Z:.
  - Streams child script stdout/stderr to stdout.log and stderr.log.
  - Beats BOTH job manifest heartbeat and VM lease heartbeat while running (so 30-60 min FEA solves never expire leases).
  - Watches for cancel.req and cleanly terminates the child if requested.
  - Captures any new stall_*.txt snapshots into the job dir and emits final structured events to events.jsonl.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

_PC_DIR = Path(__file__).resolve().parent
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))

from config import load_config, logs_dir_from_config, scratch_dir_from_config, vm_leases_dir_from_config  # noqa: E402
from jobs import append_event, read_job, update_job  # noqa: E402
import vm  # noqa: E402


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


def run_job(job_dir: Path, logs_dir: Path) -> int:
    cfg = load_config()
    job_id = job_dir.name
    mf = read_job(logs_dir, job_id)
    if mf is None:
        raise SystemExit(f"Manifest not found for job {job_id!r} in {logs_dir}")

    lease_token = _consume_lease_token(job_dir)
    lease_id = str(mf.get("lease_id") or "")
    leases_dir = vm_leases_dir_from_config(cfg)
    scratch = scratch_dir_from_config(cfg) / job_id
    scratch.mkdir(parents=True, exist_ok=True)

    heartbeat_s = float(os.environ.get("CAD_JOB_HEARTBEAT_S", "60.0"))
    poll_s = min(0.25, max(0.02, heartbeat_s / 4.0))

    started_at = time.time()
    update_job(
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
            "script": mf.get("script"),
            "lease_id": lease_id,
            "thread_id": mf.get("thread_id", ""),
        },
        now=started_at,
    )

    script = str(mf["script"])
    args = [str(a) for a in (mf.get("args") or [])]
    cwd = str(mf.get("cwd") or "") or None
    cmd = [sys.executable, "-u", script, *args]

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["CAD_JOB_ID"] = job_id
    env["CAD_JOB_DIR"] = str(job_dir)
    env["CAD_LOGS_DIR"] = str(logs_dir)
    env["CAD_SCRATCH_DIR"] = str(scratch)
    env.pop("CAD_VM_LEASE_TOKEN", None)

    stdout_path = job_dir / "stdout.log"
    stderr_path = job_dir / "stderr.log"
    cancel_path = job_dir / "cancel.req"

    cancelled = False
    exit_code = 1
    error_msg = ""
    last_beat = started_at

    try:
        with open(stdout_path, "w", encoding="utf-8", errors="replace") as out_f, open(
            stderr_path, "w", encoding="utf-8", errors="replace"
        ) as err_f:
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=out_f, stderr=err_f)
            update_job(logs_dir, job_id, child_pid=proc.pid)

            while True:
                rc = proc.poll()
                if rc is not None:
                    exit_code = int(rc)
                    break

                if cancel_path.exists() and not cancelled:
                    cancelled = True
                    try:
                        proc.terminate()
                        proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                            proc.wait(timeout=5.0)
                        except Exception:
                            pass
                    except OSError:
                        pass
                    exit_code = int(proc.returncode if proc.returncode is not None else -15)
                    break

                now = time.time()
                if now - last_beat >= heartbeat_s:
                    last_beat = now
                    try:
                        update_job(logs_dir, job_id, heartbeat_at=round(now, 3))
                    except Exception:
                        pass
                    if lease_id and lease_token:
                        try:
                            vm.beat_lease(leases_dir, lease_id, owner_token=lease_token, task=f"job:{job_id}")
                        except BaseException as exc:
                            append_event(
                                logs_dir,
                                "lease_beat_warning",
                                {"job_id": job_id, "lease_id": lease_id, "error": str(exc)},
                                now=now,
                            )
                time.sleep(poll_s)
    except Exception as exc:
        error_msg = f"runner failed to start script: {exc}"
        try:
            with open(stderr_path, "a", encoding="utf-8") as err_f:
                err_f.write(error_msg + "\n")
        except OSError:
            pass
        exit_code = 1

    finished_at = time.time()
    duration_s = round(max(0.0, finished_at - started_at), 2)
    status = "cancelled" if cancelled else ("succeeded" if exit_code == 0 else "failed")
    if status == "failed" and not error_msg:
        error_msg = _last_error_line(stderr_path)

    search_dirs = [scratch, Path(script).parent]
    if cwd:
        search_dirs.append(Path(cwd))
    stall_files = _collect_stalls(search_dirs, started_at, job_dir)

    update_job(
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
    event_name = "job_cancelled" if cancelled else ("job_finished" if exit_code == 0 else "job_failed")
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


def spawn_detached(job_dir: Path, logs_dir: Path) -> int:
    """Spawn a fresh job_runner.py detached from the caller's stdio/console/process group and return its PID."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "--job-dir", str(job_dir), "--logs-dir", str(logs_dir)]
    boot_err = job_dir / "runner_boot.err"
    kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        # Break away from any Parallels exec job object if permitted; fall back cleanly if denied.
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
    parser.add_argument("--detach", action="store_true", help="Spawn runner fully detached, print PID, and exit immediately")
    args = parser.parse_args(argv)
    jdir = Path(args.job_dir)
    ldir = Path(args.logs_dir) if args.logs_dir else (jdir.parent.parent if jdir.parent.name == "jobs" else logs_dir_from_config())
    if args.detach:
        pid = spawn_detached(jdir, ldir)
        print(pid, flush=True)
        return 0
    return run_job(jdir, ldir)


if __name__ == "__main__":
    sys.exit(main())
