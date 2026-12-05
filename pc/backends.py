"""Pluggable execution backends for cad-daddy: Parallels VM (macOS->VM), Local (Windows/POSIX), and HTTP (remote/Tailscale).

All backends expose the same operations so CLI callers, agents, and future UIs stay agnostic to where CAD runs.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_PC_DIR = Path(__file__).resolve().parent
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))

from config import (  # noqa: E402
    allowed_script_roots_from_config,
    api_token_from_config,
    git_sha,
    guest_repo_share_from_config,
    logs_dir_from_config,
    vm_leases_dir_from_config,
)
import jobs  # noqa: E402
import vm  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_BUSY = 3
EXIT_UNAVAILABLE = 4
EXIT_TIMEOUT = 5


class BackendError(RuntimeError):
    def __init__(self, message: str, *, exit_code: int = EXIT_ERROR):
        super().__init__(message)
        self.exit_code = exit_code


def _fail_unstarted_job(logs_dir: Path, manifest: dict[str, Any], error: str) -> None:
    """Mark a queued job failed before runner start, recording finished_at and a job_failed event."""
    now = time.time()
    job_id = str(manifest["job_id"])
    _, changed = jobs.update_job_if_nonterminal(
        logs_dir,
        job_id,
        status="failed",
        heartbeat_at=round(now, 3),
        finished_at=round(now, 3),
        duration_s=0.0,
        error=error,
    )
    if not changed:
        return
    jobs.append_event(
        logs_dir,
        "job_failed",
        {
            "job_id": job_id,
            "status": "failed",
            "exit_code": None,
            "duration_s": 0.0,
            "script": manifest.get("script", ""),
            "lease_id": manifest.get("lease_id", ""),
            "thread_id": manifest.get("thread_id", ""),
            "harness": manifest.get("harness", ""),
            "model": manifest.get("model", ""),
            "stall_files": [],
            "error": error,
            "stage": "launch",
        },
        now=now,
    )


def _read_valid_pid(pid_file: Path) -> int | None:
    """Read a positive ASCII integer PID (<= 10 digits) from an atomically published PID file."""
    if not pid_file.is_file():
        return None
    try:
        raw = pid_file.read_bytes()
    except OSError:
        return None
    if len(raw) > 32:
        return None
    try:
        txt = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if not txt or len(txt) > 10 or not txt.isdigit():
        return None
    val = int(txt)
    return val if val > 0 else None


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    """Never forward Authorization bearer tokens across HTTP redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise urllib.error.HTTPError(req.full_url, code, f"Refusing HTTP redirect ({code}) to {newurl}", headers, fp)


def _local_capabilities(cfg: dict[str, Any]) -> dict[str, Any]:
    is_win = os.name == "nt"
    sw_exe = Path(r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe")
    has_sw = is_win and sw_exe.is_file()
    kernels = ["python"]
    if has_sw:
        kernels.append("solidworks")
    return {
        "platform": sys.platform,
        "can_run_solidworks": has_sw,
        "kernels": kernels,
        "profiles": cfg.get("vm", {}).get("profiles", {}),
    }


class LocalBackend:
    """Runs detached jobs directly on the current host (Windows workstation, inside VM, or local POSIX)."""

    name = "local"

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.logs_dir = logs_dir_from_config(cfg)
        self.leases_dir = vm_leases_dir_from_config(cfg)
        self.allowed_roots = allowed_script_roots_from_config(cfg)

    def health(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "ok": True,
            "cad_daddy_sha": git_sha(),
            "platform": sys.platform,
            "capabilities": _local_capabilities(self.cfg),
            "logs_dir": str(self.logs_dir),
            "leases_dir": str(self.leases_dir),
        }

    def submit_job(
        self,
        *,
        script: str,
        args: list[str] | tuple[str, ...] = (),
        cwd: str = "",
        request_id: str = "",
        lease_id: str = "",
        owner_token: str = "",
        thread_id: str = "",
        harness: str = "",
        model: str = "",
        profile: str = "",
        allow_no_lease: bool = True,
        require_lease: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        try:
            clean_script = jobs.validate_script_path(script, cwd=cwd, allowed_roots=self.allowed_roots)
        except ValueError as exc:
            raise BackendError(str(exc), exit_code=EXIT_USAGE) from None

        resolved_lid = lease_id
        resolved_tok = owner_token
        if require_lease or not allow_no_lease:
            try:
                creds = vm._require_and_beat_lease(
                    self.leases_dir,
                    lease_id or None,
                    owner_token or None,
                    allow_no_lease=False,
                )
            except SystemExit as exc:
                raise BackendError(str(exc), exit_code=EXIT_BUSY) from None
            resolved_lid, resolved_tok = creds or ("", "")
            if resolved_lid:
                lease_rec = vm._read_single_lease(self.leases_dir, resolved_lid) or {}
                thread_id = thread_id or str(lease_rec.get("thread_id") or "")
                harness = harness or str(lease_rec.get("harness") or "")
                model = model or str(lease_rec.get("model") or "")
                profile = profile or str(lease_rec.get("profile") or "")

        try:
            manifest, created = jobs.create_job(
                self.logs_dir,
                script=clean_script,
                args=args,
                cwd=cwd,
                backend=self.name,
                request_id=request_id,
                lease_id=resolved_lid,
                leases_dir=str(self.leases_dir),
                thread_id=thread_id,
                harness=harness,
                model=model,
                profile=profile,
            )
        except jobs.RequestConflictError as exc:
            raise BackendError(str(exc), exit_code=EXIT_BUSY) from None
        except ValueError as exc:
            raise BackendError(str(exc), exit_code=EXIT_USAGE) from None

        if not created:
            return manifest, False

        job_id = manifest["job_id"]
        jdir = jobs.job_dir(self.logs_dir, job_id)
        if resolved_tok:
            jobs.write_ephemeral_lease_token(self.logs_dir, job_id, resolved_tok)

        runner = _PC_DIR / "job_runner.py"
        cmd = [sys.executable, str(runner), "--job-dir", str(jdir), "--logs-dir", str(self.logs_dir)]
        for root in self.allowed_roots:
            cmd.extend(["--allowed-root", str(root)])
        boot_err = jdir / "runner_boot.err"
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            kwargs["creationflags"] = no_win | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True

        try:
            with open(boot_err, "w", encoding="utf-8") as err_f:
                proc = subprocess.Popen(cmd, stderr=err_f, **kwargs)
        except Exception as exc:
            (jdir / ".lease_token").unlink(missing_ok=True)
            _fail_unstarted_job(self.logs_dir, manifest, f"failed to spawn local runner: {exc}")
            raise BackendError(f"Failed to launch detached runner: {exc}", exit_code=EXIT_ERROR) from None
        manifest = jobs.update_job(self.logs_dir, job_id, runner_pid=proc.pid)
        return manifest, True

    def get_job(self, job_id: str) -> dict[str, Any]:
        try:
            mf = jobs.read_job(self.logs_dir, job_id)
        except ValueError as exc:
            raise BackendError(str(exc), exit_code=EXIT_USAGE) from None
        if mf is None:
            raise BackendError(f"Job not found: {job_id}", exit_code=EXIT_ERROR)
        return mf

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        return jobs.list_jobs(self.logs_dir, limit=limit)

    def get_logs(self, job_id: str, *, stream: str = "combined", tail: int = 200) -> dict[str, Any]:
        try:
            return jobs.read_job_logs(self.logs_dir, job_id, stream=stream, tail=tail)
        except ValueError as exc:
            raise BackendError(str(exc), exit_code=EXIT_USAGE) from None
        except FileNotFoundError as exc:
            raise BackendError(str(exc), exit_code=EXIT_ERROR) from None

    def cancel_job(self, job_id: str, *, reason: str = "user requested") -> dict[str, Any]:
        try:
            return jobs.request_cancel(self.logs_dir, job_id, reason=reason)
        except ValueError as exc:
            raise BackendError(str(exc), exit_code=EXIT_USAGE) from None
        except FileNotFoundError as exc:
            raise BackendError(str(exc), exit_code=EXIT_ERROR) from None


class ParallelsBackend:
    """Drives detached CAD jobs inside a local Parallels Windows VM from macOS via prlctl + shared drive."""

    name = "parallels"

    def __init__(self, cfg: dict[str, Any], vm_name: str | None = None):
        self.cfg = cfg
        self.vm_name = vm_name or cfg["vm"]["name"]
        self.logs_dir = logs_dir_from_config(cfg)
        self.leases_dir = vm_leases_dir_from_config(cfg)
        self.share_drive = str(cfg["vm"].get("share_drive") or "Z:")
        self.allowed_roots = allowed_script_roots_from_config(cfg)

    def _guest_allowed_roots(self) -> list[str]:
        """Translate host-validated allowed_script_roots into Windows guest paths for job_runner.py."""
        drive_prefix = self.share_drive.rstrip("\\/").lower() + "\\"
        roots: list[str] = []
        for r in self.allowed_roots:
            gr = jobs.to_guest_path(str(r), share_drive=self.share_drive)
            if not gr:
                continue
            if any(ch in gr for ch in ('"', "\x00", "\n", "\r")):
                raise BackendError(
                    f"Cannot transport allowed_script_root {gr!r} to {self.vm_name}: contains unsupported quote/control characters.",
                    exit_code=EXIT_USAGE,
                )
            if not (gr.lower().startswith(drive_prefix) or gr.startswith("\\\\") or (len(gr) >= 3 and gr[1] == ":")):
                continue
            # Avoid trailing backslash before a closing quote in Windows MSVCRT argv parsing (e.g. "Z:\").
            if gr.endswith("\\") and len(gr) == 3 and gr[1] == ":":
                gr = gr + "."
            else:
                gr = gr.rstrip("\\")
            if gr not in roots:
                roots.append(gr)
        if self.allowed_roots and not roots:
            raise BackendError(
                f"None of allowed_script_roots {[str(r) for r in self.allowed_roots]} map into guest share {self.share_drive}\\.",
                exit_code=EXIT_USAGE,
            )
        return roots

    def health(self) -> dict[str, Any]:
        try:
            info = vm.vm_info(self.vm_name)
        except SystemExit as exc:
            raise BackendError(str(exc), exit_code=EXIT_UNAVAILABLE) from None
        host_gb = vm.host_total_ram_gb()
        omlx_url = str(self.cfg["vm"].get("omlx_health_url", "") or "").strip()
        omlx = vm.omlx_loaded_memory(omlx_url, str(self.cfg["vm"].get("omlx_key_file", "") or ""))
        mem_gb = (info["mem_mb"] or 0) / 1024.0
        fit_ok, fit_msg = (
            vm.check_memory_fit(
                mem_gb,
                host_gb,
                omlx["memory_gb"] if omlx else 0.0,
                float(self.cfg["vm"].get("host_reserve_gb", 16.0)),
                omlx_known=omlx is not None,
                omlx_configured=bool(omlx_url),
            )
            if host_gb > 0
            else (True, "unknown host RAM")
        )
        sw_state, sw_detail = ("stopped", "")
        if info["state"] == "running":
            sw_state, sw_detail = vm.guest_solidworks_state(self.vm_name)
        leases = vm.load_leases(self.leases_dir)
        active_leases = [
            {
                "lease_id": l.get("lease_id"),
                "thread_id": l.get("thread_id"),
                "harness": l.get("harness"),
                "state": vm.lease_status_info(l)[0],
            }
            for l in leases
        ]
        return {
            "backend": self.name,
            "ok": info["state"] == "running" and sw_state != "unknown",
            "cad_daddy_sha": git_sha(),
            "capabilities": {
                "platform": "win32-guest",
                "can_run_solidworks": info["state"] == "running" and sw_state != "unknown",
                "kernels": ["python", "solidworks"],
                "profiles": self.cfg.get("vm", {}).get("profiles", {}),
            },
            "vm": {
                "name": info["name"] or self.vm_name,
                "state": info["state"],
                "mem_gb": round(mem_gb, 1),
                "cpus": info["cpus"],
            },
            "memory_budget": {"ok": fit_ok, "detail": fit_msg},
            "solidworks": {"state": sw_state, "detail": sw_detail},
            "leases": active_leases,
            "logs_dir": str(self.logs_dir),
            "leases_dir": str(self.leases_dir),
        }

    def submit_job(
        self,
        *,
        script: str,
        args: list[str] | tuple[str, ...] = (),
        cwd: str = "",
        request_id: str = "",
        lease_id: str = "",
        owner_token: str = "",
        thread_id: str = "",
        harness: str = "",
        model: str = "",
        profile: str = "",
        allow_no_lease: bool = False,
        require_lease: bool = True,
    ) -> tuple[dict[str, Any], bool]:
        try:
            clean_script = jobs.validate_script_path(
                script, cwd=cwd, allowed_roots=self.allowed_roots, share_drive=self.share_drive
            )
        except ValueError as exc:
            raise BackendError(str(exc), exit_code=EXIT_USAGE) from None

        try:
            creds = vm._require_and_beat_lease(
                self.leases_dir,
                lease_id or None,
                owner_token or None,
                allow_no_lease=allow_no_lease and not require_lease,
            )
        except SystemExit as exc:
            raise BackendError(str(exc), exit_code=EXIT_BUSY) from None

        resolved_lid = creds[0] if creds else ""
        resolved_tok = creds[1] if creds else ""
        if resolved_lid:
            lease_rec = vm._read_single_lease(self.leases_dir, resolved_lid) or {}
            thread_id = thread_id or str(lease_rec.get("thread_id") or "")
            harness = harness or str(lease_rec.get("harness") or "")
            model = model or str(lease_rec.get("model") or "")
            profile = profile or str(lease_rec.get("profile") or "")

        guest_repo = guest_repo_share_from_config(self.cfg)
        guest_script = jobs.to_guest_path(clean_script, share_drive=self.share_drive)
        guest_cwd = jobs.to_guest_path(cwd, share_drive=self.share_drive) if cwd else guest_repo
        guest_leases_dir = jobs.to_guest_path(str(self.leases_dir), share_drive=self.share_drive)

        try:
            manifest, created = jobs.create_job(
                self.logs_dir,
                script=guest_script,
                args=args,
                cwd=guest_cwd,
                backend=self.name,
                request_id=request_id,
                lease_id=resolved_lid,
                leases_dir=guest_leases_dir,
                thread_id=thread_id,
                harness=harness,
                model=model,
                profile=profile,
            )
        except jobs.RequestConflictError as exc:
            raise BackendError(str(exc), exit_code=EXIT_BUSY) from None
        except ValueError as exc:
            raise BackendError(str(exc), exit_code=EXIT_USAGE) from None

        if not created:
            return manifest, False

        job_id = manifest["job_id"]
        # Re-check drain barrier AFTER creating the queued manifest (which `vm.py stop` inspects)
        # so a concurrent `stop --release-lease` cannot enter drain and race past our launch.
        drain = vm.read_drain_state(self.leases_dir)
        if drain is not None:
            err = f"VM is draining ({drain.get('reason') or 'shutdown in progress'}); refusing job launch"
            _fail_unstarted_job(self.logs_dir, manifest, err)
            raise BackendError(err, exit_code=EXIT_BUSY)
        try:
            info = vm.vm_info(self.vm_name)
        except SystemExit as exc:
            _fail_unstarted_job(self.logs_dir, manifest, str(exc))
            raise BackendError(str(exc), exit_code=EXIT_UNAVAILABLE) from None
        if info["state"] != "running":
            err = f"VM {self.vm_name} is {info['state']}. Start it first: cad vm start --profile model --lease ..."
            _fail_unstarted_job(self.logs_dir, manifest, err)
            raise BackendError(err, exit_code=EXIT_UNAVAILABLE)

        if resolved_tok:
            jobs.write_ephemeral_lease_token(self.logs_dir, job_id, resolved_tok)

        guest_logs_dir = jobs.to_guest_path(str(self.logs_dir), share_drive=self.share_drive)
        guest_job_dir = jobs.to_guest_path(str(jobs.job_dir(self.logs_dir, job_id)), share_drive=self.share_drive)
        guest_runner = f"{guest_repo}\\pc\\job_runner.py"
        jdir = jobs.job_dir(self.logs_dir, job_id)
        try:
            guest_roots = self._guest_allowed_roots()
        except BackendError as exc:
            try:
                (jdir / ".lease_token").unlink(missing_ok=True)
            except OSError:
                pass
            _fail_unstarted_job(self.logs_dir, manifest, str(exc))
            raise
        root_flags = "".join(f' --allowed-root "{gr}"' for gr in guest_roots)
        vbs_root_flags = "".join(f' --allowed-root ""{gr}""' for gr in guest_roots)

        # Spawn job_runner.py detached in the logged-in user session via System32 wscript.exe (GUI subsystem: zero
        # Windows Terminal popups, always on system PATH unlike user-installed pythonw, and WshShell.Run expands user
        # PATH with SW_HIDE=0). Both WshShell.Run and cmd.exe expand `%NAME%`, so bypass both with direct `python`
        # argv whenever any path contains `%`.
        pid_file = jdir / "runner_detach.pid"
        runner_lock = jdir / ".runner.lock"
        all_paths = [guest_runner, guest_job_dir, guest_logs_dir, *guest_roots]
        has_percent = any("%" in p for p in all_paths)

        launched_pid: int | None = None
        res: subprocess.CompletedProcess[str]
        if has_percent:
            root_argv: list[str] = []
            for gr in guest_roots:
                root_argv.extend(["--allowed-root", gr])
            try:
                res = vm._prlctl(
                    "exec",
                    self.vm_name,
                    "--current-user",
                    "python",
                    guest_runner,
                    "--detach",
                    "--job-dir",
                    guest_job_dir,
                    "--logs-dir",
                    guest_logs_dir,
                    *root_argv,
                    check=False,
                )
            except (OSError, SystemExit) as exc:
                try:
                    (jdir / ".lease_token").unlink(missing_ok=True)
                except OSError:
                    pass
                err = f"failed to launch guest runner: {exc}"
                _fail_unstarted_job(self.logs_dir, manifest, err)
                raise BackendError(f"Failed to launch detached runner in {self.vm_name}: {exc}", exit_code=EXIT_UNAVAILABLE) from None
        else:
            vbs_file = jdir / "launch.vbs"
            vbs_args = f'""{guest_runner}"" --detach --job-dir ""{guest_job_dir}"" --logs-dir ""{guest_logs_dir}""{vbs_root_flags}'
            try:
                # Write UTF-16 with BOM so Windows Script Host decodes non-ASCII paths cleanly.
                vbs_file.write_text(
                    "On Error Resume Next\n"
                    'Set sh = CreateObject("WScript.Shell")\n'
                    f'rc = sh.Run("pythonw {vbs_args}", 0, True)\n'
                    "If Err.Number <> 0 Or rc <> 0 Then\n"
                    "  Err.Clear\n"
                    f'  sh.Run "python {vbs_args}", 0, True\n'
                    "End If\n",
                    encoding="utf-16",
                )
            except OSError as exc:
                try:
                    (jdir / ".lease_token").unlink(missing_ok=True)
                except OSError:
                    pass
                err = f"failed to write guest launcher script: {exc}"
                _fail_unstarted_job(self.logs_dir, manifest, err)
                raise BackendError(f"Failed to launch detached runner in {self.vm_name}: {err}", exit_code=EXIT_UNAVAILABLE) from None

            guest_vbs = f"{guest_job_dir}\\launch.vbs"
            try:
                res = vm._prlctl(
                    "exec",
                    self.vm_name,
                    "--current-user",
                    "wscript.exe",
                    "//B",
                    "//NoLogo",
                    guest_vbs,
                    check=False,
                )
            except (OSError, SystemExit) as exc:
                try:
                    (jdir / ".lease_token").unlink(missing_ok=True)
                except OSError:
                    pass
                err = f"failed to launch guest runner: {exc}"
                _fail_unstarted_job(self.logs_dir, manifest, err)
                raise BackendError(f"Failed to launch detached runner in {self.vm_name}: {exc}", exit_code=EXIT_UNAVAILABLE) from None

            launched_pid = _read_valid_pid(pid_file)
            if res.returncode == 0 and launched_pid is None and not runner_lock.is_file():
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    launched_pid = _read_valid_pid(pid_file)
                    if launched_pid is not None or runner_lock.is_file():
                        break
                    time.sleep(0.1)
            # Re-check acknowledgment markers regardless of wscript exit code before falling back.
            if launched_pid is None:
                launched_pid = _read_valid_pid(pid_file)
            runner_started = launched_pid is not None or runner_lock.is_file()
            if not runner_started:
                try:
                    cmd_line = f'python "{guest_runner}" --detach --job-dir "{guest_job_dir}" --logs-dir "{guest_logs_dir}"{root_flags}'
                    res = vm._prlctl("exec", self.vm_name, "--current-user", "cmd.exe", "/v:off", "/c", cmd_line, check=False)
                except (OSError, SystemExit) as exc:
                    if not runner_lock.is_file() and _read_valid_pid(pid_file) is None:
                        try:
                            (jdir / ".lease_token").unlink(missing_ok=True)
                        except OSError:
                            pass
                        err = f"failed to launch guest runner: {exc}"
                        _fail_unstarted_job(self.logs_dir, manifest, err)
                        raise BackendError(f"Failed to launch detached runner in {self.vm_name}: {exc}", exit_code=EXIT_UNAVAILABLE) from None
                launched_pid = _read_valid_pid(pid_file)

        if launched_pid is None:
            launched_pid = _read_valid_pid(pid_file)
        if launched_pid is None and not runner_lock.is_file() and res.returncode == 0:
            pid_line = (res.stdout or "").strip().splitlines()
            cand = pid_line[-1].strip() if pid_line else ""
            if cand.isascii() and cand.isdigit() and len(cand) <= 10 and int(cand) > 0:
                launched_pid = int(cand)
        runner_started = launched_pid is not None or runner_lock.is_file()
        if (res.returncode != 0 or not runner_started) and not runner_started:
            try:
                (jdir / ".lease_token").unlink(missing_ok=True)
            except OSError:
                pass
            if res.returncode != 0:
                err = (res.stderr or res.stdout or f"prlctl exit {res.returncode}").strip()
            else:
                err = "guest runner exited without reporting a PID or claiming the job"
            _fail_unstarted_job(self.logs_dir, manifest, f"failed to launch guest runner: {err}")
            raise BackendError(f"Failed to launch detached runner in {self.vm_name}: {err}", exit_code=EXIT_UNAVAILABLE)

        if launched_pid is not None:
            manifest = jobs.update_job_if_nonterminal(self.logs_dir, job_id, runner_pid=launched_pid)[0]
        return manifest, True

    def get_job(self, job_id: str) -> dict[str, Any]:
        try:
            mf = jobs.read_job(self.logs_dir, job_id)
        except ValueError as exc:
            raise BackendError(str(exc), exit_code=EXIT_USAGE) from None
        if mf is None:
            raise BackendError(f"Job not found: {job_id}", exit_code=EXIT_ERROR)
        return mf

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        return jobs.list_jobs(self.logs_dir, limit=limit)

    def get_logs(self, job_id: str, *, stream: str = "combined", tail: int = 200) -> dict[str, Any]:
        try:
            return jobs.read_job_logs(self.logs_dir, job_id, stream=stream, tail=tail)
        except ValueError as exc:
            raise BackendError(str(exc), exit_code=EXIT_USAGE) from None
        except FileNotFoundError as exc:
            raise BackendError(str(exc), exit_code=EXIT_ERROR) from None

    def cancel_job(self, job_id: str, *, reason: str = "user requested") -> dict[str, Any]:
        try:
            return jobs.request_cancel(self.logs_dir, job_id, reason=reason)
        except ValueError as exc:
            raise BackendError(str(exc), exit_code=EXIT_USAGE) from None
        except FileNotFoundError as exc:
            raise BackendError(str(exc), exit_code=EXIT_ERROR) from None


class HttpBackend:
    """Frontend-agnostic HTTP/HTTPS client talking /v1/... to a remote `cad serve` (over Tailscale, tunnel, or LAN)."""

    name = "http"

    def __init__(self, endpoint: str, token: str = "", *, timeout_s: float = 15.0):
        self.endpoint = endpoint.rstrip("/")
        self.token = token.strip()
        self.timeout_s = timeout_s
        self._opener = urllib.request.build_opener(_RejectRedirects())

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.endpoint}{path}"
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if extra_headers:
            headers.update(extra_headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(raw)
                msg = err_obj.get("error") or raw
                code = int(err_obj.get("exit_code") or (EXIT_BUSY if exc.code == 409 else EXIT_USAGE if exc.code == 400 else EXIT_ERROR))
            except ValueError:
                msg = raw or f"HTTP {exc.code}"
                code = EXIT_BUSY if exc.code == 409 else EXIT_USAGE if exc.code == 400 else EXIT_ERROR
            raise BackendError(f"Remote {method} {path} failed ({exc.code}): {msg}", exit_code=code) from None
        except (urllib.error.URLError, OSError) as exc:
            raise BackendError(f"Could not reach cad endpoint {self.endpoint}: {exc}", exit_code=EXIT_UNAVAILABLE) from None

    def health(self) -> dict[str, Any]:
        res = self._request("GET", "/v1/health")
        res["remote_endpoint"] = self.endpoint
        return res

    def submit_job(
        self,
        *,
        script: str,
        args: list[str] | tuple[str, ...] = (),
        cwd: str = "",
        request_id: str = "",
        lease_id: str = "",
        owner_token: str = "",
        thread_id: str = "",
        harness: str = "",
        model: str = "",
        profile: str = "",
        allow_no_lease: bool = False,
        require_lease: bool = True,
    ) -> tuple[dict[str, Any], bool]:
        payload = {
            "script": script,
            "args": list(args),
            "cwd": cwd,
            "request_id": request_id,
            "lease_id": lease_id,
            "owner_token": owner_token,
            "thread_id": thread_id,
            "harness": harness,
            "model": model,
            "profile": profile,
        }
        res = self._request("POST", "/v1/jobs", payload)
        return res["job"], bool(res.get("created", True))

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}")["job"]

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        return self._request("GET", f"/v1/jobs?limit={int(limit)}")["jobs"]

    def get_logs(self, job_id: str, *, stream: str = "combined", tail: int = 200) -> dict[str, Any]:
        q = urllib.parse.urlencode({"stream": stream, "tail": int(tail)})
        return self._request("GET", f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}/logs?{q}")

    def cancel_job(self, job_id: str, *, reason: str = "user requested") -> dict[str, Any]:
        return self._request("POST", f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}/cancel", {"reason": reason})

    # Remote lease proxy methods (used when CAD_ENDPOINT is set so agents acquire leases on the right authority)
    def list_leases(self) -> dict[str, Any]:
        return self._request("GET", "/v1/leases")

    def acquire_lease(self, **kwargs: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/leases", kwargs)["lease"]

    def beat_lease(self, lease_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._request("POST", f"/v1/leases/{urllib.parse.quote(lease_id, safe='')}/beat", kwargs)["lease"]

    def release_lease(self, lease_id: str, *, owner_token: str) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/v1/leases/{urllib.parse.quote(lease_id, safe='')}",
            extra_headers={"X-Lease-Token": owner_token},
        )


def resolve_backend(
    cfg: dict[str, Any],
    *,
    backend_name: str = "",
    endpoint: str = "",
    token: str = "",
    vm_name: str | None = None,
) -> LocalBackend | ParallelsBackend | HttpBackend:
    ep = (endpoint or cfg.get("backend", {}).get("endpoint") or "").strip()
    choice = (backend_name or cfg.get("backend", {}).get("default") or "auto").strip().lower()
    if ep or choice == "http":
        if not ep:
            raise BackendError("Backend 'http' requires --endpoint or CAD_ENDPOINT.", exit_code=EXIT_USAGE)
        tok = token or api_token_from_config(cfg)
        return HttpBackend(ep, token=tok)
    if choice == "parallels":
        return ParallelsBackend(cfg, vm_name=vm_name)
    if choice == "local":
        return LocalBackend(cfg)
    if choice == "auto":
        if sys.platform == "darwin" and shutil.which("prlctl"):
            return ParallelsBackend(cfg, vm_name=vm_name)
        return LocalBackend(cfg)
    raise BackendError(f"Unknown backend {choice!r}; choose from: auto, parallels, local, http", exit_code=EXIT_USAGE)
