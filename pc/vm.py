"""Manage the local Parallels Windows CAD VM (joey-vm) and mandatory agent leases.

    python pc/vm.py status
    python pc/vm.py lease acquire <id> --thread-id <tid> [--harness t3-code] [--model M] [--profile model] [--task "..."]
    python pc/vm.py lease beat <id> [--task "..."]
    python pc/vm.py lease release <id>
    python pc/vm.py lease list
    python pc/vm.py lease prune
    python pc/vm.py start [--profile slice|model|fea|heavy] [--lease <id> --thread-id <tid> ...]
    python pc/vm.py exec --lease <id> [--cwd WIN_DIR] -- <command...>
    python pc/vm.py selftest --lease <id> [stepin|model|beam|...]
    python pc/vm.py stop [--release-lease <id>] [--suspend] [--force]

MANDATORY LEASE RULE:
  Any agent or model interacting with joey-vm MUST hold an active lease in the shared lease folder
  (macOS: ~/.cad-daddy/vm-leases  <->  joey-vm: Z:\\.cad-daddy\\vm-leases). `exec` and `selftest`
  require `--lease <id>` (or CAD_VM_LEASE env var) and automatically refresh its heartbeat on every
  invocation. `stop` refuses while any active lease (or SolidWorks/solver process) exists and prints
  each holder's harness and thread_id so another agent can verify whether that thread is truly idle.

Stdlib only; `lease` subcommands work on both macOS and Windows. VM lifecycle subcommands wrap
`prlctl` on macOS.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_PC_DIR = Path(__file__).resolve().parent
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))
from config import load_config, vm_leases_dir_from_config  # noqa: E402

LEASE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


# ---- VM lease registry (shared between macOS host and joey-vm guest) -----------------------------------

def _validate_lease_id(lease_id: str) -> str:
    if not LEASE_NAME_RE.fullmatch(lease_id):
        raise SystemExit(
            f"Invalid lease id {lease_id!r}: use 1-64 chars of lowercase letters, digits, '.', '_' or '-'."
        )
    return lease_id


def _lease_file(leases_dir: Path, lease_id: str) -> Path:
    return leases_dir / f"{_validate_lease_id(lease_id)}.json"


def _pid_alive_on_this_host(pid: int | None) -> bool | None:
    """Return True/False if `pid` can be checked locally, or None if no PID."""
    if not pid or pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            SYNCHRONIZE = 0x00100000
            h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
            if not h:
                return False
            ctypes.windll.kernel32.CloseHandle(h)
            return True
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


def _current_host_tag() -> str:
    return socket.gethostname().lower()


def _write_lease_atomic(leases_dir: Path, data: dict[str, Any]) -> Path:
    leases_dir.mkdir(parents=True, exist_ok=True)
    target = _lease_file(leases_dir, data["lease_id"])
    tmp = leases_dir / f".{data['lease_id']}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def lease_status_info(
    lease: dict[str, Any],
    *,
    now: float | None = None,
    this_host: str | None = None,
    pid_check=_pid_alive_on_this_host,
) -> tuple[str, str]:
    """Return (state, reason) where state is 'active', 'stale', or 'broken'."""
    if lease.get("broken"):
        return "broken", f"unreadable lease file {lease.get('file', '')}"
    t = time.time() if now is None else now
    hb = float(lease.get("heartbeat_at", 0.0))
    ttl = float(lease.get("ttl_s", 900.0))
    age_s = max(0.0, t - hb)
    if age_s > ttl:
        return "stale", f"expired ({age_s:.0f}s > ttl {ttl:.0f}s)"
    host = _current_host_tag() if this_host is None else this_host
    if lease.get("host") == host and lease.get("pid"):
        alive = pid_check(int(lease["pid"]))
        if alive is False:
            return "stale", f"local pid {lease['pid']} exited"
    return "active", f"beat {age_s:.0f}s ago (ttl {ttl:.0f}s)"


def load_leases(leases_dir: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not leases_dir.is_dir():
        return out
    for f in sorted(leases_dir.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(d, dict) or not d.get("lease_id") or not isinstance(d.get("heartbeat_at"), (int, float)):
                raise ValueError("missing lease_id or heartbeat_at")
            out.append(d)
        except (OSError, ValueError):
            out.append({"lease_id": f.stem, "broken": True, "file": str(f), "heartbeat_at": 0.0})
    return out


def acquire_lease(
    leases_dir: Path,
    lease_id: str,
    *,
    thread_id: str,
    harness: str = "t3-code",
    model: str = "",
    profile: str = "",
    task: str = "",
    ttl_s: float = 900.0,
    pid: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    _validate_lease_id(lease_id)
    if not thread_id or not thread_id.strip():
        raise SystemExit("--thread-id is required when acquiring a VM lease (e.g. your T3 thread ID or session ID).")
    t = time.time() if now is None else now
    data: dict[str, Any] = {
        "lease_id": lease_id,
        "harness": harness.strip() or "unknown",
        "thread_id": thread_id.strip(),
        "model": model.strip(),
        "host": _current_host_tag(),
        "pid": pid,
        "profile": profile.strip(),
        "task": task.strip(),
        "started_at": t,
        "heartbeat_at": t,
        "ttl_s": float(ttl_s),
    }
    _write_lease_atomic(leases_dir, data)
    return data


def beat_lease(
    leases_dir: Path,
    lease_id: str,
    *,
    task: str | None = None,
    ttl_s: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    f = _lease_file(leases_dir, lease_id)
    if not f.is_file():
        raise SystemExit(
            f"No VM lease {lease_id!r} in {leases_dir}. Acquire one first:\n"
            f"  python3 pc/vm.py lease acquire {lease_id} --thread-id <your-thread-id> --harness <harness> --task \"...\""
        )
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Lease file {f} is unreadable ({exc}); re-acquire or prune it.") from None
    data["heartbeat_at"] = time.time() if now is None else now
    if task is not None:
        data["task"] = task.strip()
    if ttl_s is not None:
        data["ttl_s"] = float(ttl_s)
    _write_lease_atomic(leases_dir, data)
    return data


def release_lease(leases_dir: Path, lease_id: str) -> bool:
    f = _lease_file(leases_dir, lease_id)
    if f.exists():
        f.unlink()
        return True
    return False


def prune_leases(
    leases_dir: Path,
    *,
    now: float | None = None,
    this_host: str | None = None,
    pid_check=_pid_alive_on_this_host,
) -> list[str]:
    removed: list[str] = []
    for lease in load_leases(leases_dir):
        state, _ = lease_status_info(lease, now=now, this_host=this_host, pid_check=pid_check)
        if state in ("stale", "broken"):
            p = Path(lease["file"]) if lease.get("broken") else _lease_file(leases_dir, lease["lease_id"])
            p.unlink(missing_ok=True)
            removed.append(lease["lease_id"])
    return removed


def active_blocking_leases(
    leases_dir: Path,
    *,
    ignore_lease_id: str | None = None,
    now: float | None = None,
    this_host: str | None = None,
    pid_check=_pid_alive_on_this_host,
) -> list[tuple[dict[str, Any], str]]:
    blockers: list[tuple[dict[str, Any], str]] = []
    for lease in load_leases(leases_dir):
        if ignore_lease_id and lease.get("lease_id") == ignore_lease_id:
            continue
        state, reason = lease_status_info(lease, now=now, this_host=this_host, pid_check=pid_check)
        if state in ("active", "broken"):
            blockers.append((lease, reason))
    return blockers


def format_lease_line(lease: dict[str, Any], state: str, reason: str) -> str:
    lid = lease.get("lease_id", "?")
    if state == "broken":
        return f"  [BROKEN] {lid:20s} {reason}"
    harness = lease.get("harness") or "?"
    tid = lease.get("thread_id") or "?"
    model = f" ({lease['model']})" if lease.get("model") else ""
    prof = f" [{lease['profile']}]" if lease.get("profile") else ""
    task = f" - {lease['task']}" if lease.get("task") else ""
    return f"  [{state.upper():6s}] {lid:20s} {harness}{model} thread={tid}{prof} | {reason}{task}"


def _require_and_beat_lease(leases_dir: Path, lease_id: str | None, *, allow_no_lease: bool) -> str | None:
    if allow_no_lease:
        return None
    lid = lease_id or os.environ.get("CAD_VM_LEASE", "").strip()
    if not lid:
        raise SystemExit(
            "Refusing to run in joey-vm without an active VM lease.\n"
            "Every agent interacting with joey-vm MUST acquire and maintain a lease:\n"
            "  python3 pc/vm.py lease acquire <lease-id> --thread-id <your-thread-id> --harness t3-code --task \"...\"\n"
            "Then pass `--lease <lease-id>` (or set CAD_VM_LEASE=<lease-id>) on every `exec` / `selftest` call."
        )
    beat_lease(leases_dir, lid)
    return lid


# ---- Parallels VM inspection & host memory budget -------------------------------------------------------

def parse_vm_info(text: str) -> dict[str, Any]:
    """Parse key fields from `prlctl list -i <name>` output."""
    info: dict[str, Any] = {
        "id": None,
        "name": None,
        "state": "unknown",
        "mem_mb": None,
        "cpus": None,
        "ips": [],
    }
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("ID:"):
            info["id"] = s.split(":", 1)[1].strip()
        elif s.startswith("Name:"):
            info["name"] = s.split(":", 1)[1].strip()
        elif s.startswith("State:"):
            info["state"] = s.split(":", 1)[1].strip().lower()
        elif s.startswith("memory ") and "size=" in s:
            m = re.search(r"size=(\d+)Mb", s, re.IGNORECASE)
            if m:
                info["mem_mb"] = int(m.group(1))
        elif s.startswith("cpu ") and "cpus=" in s:
            m = re.search(r"cpus=(\d+)", s)
            if m:
                info["cpus"] = int(m.group(1))
        elif s.startswith("IP Addresses:"):
            raw = s.split(":", 1)[1].strip()
            if raw:
                info["ips"] = [p.strip() for p in raw.split(",") if p.strip()]
    return info


def check_memory_fit(
    vm_mem_gb: float,
    host_total_gb: float,
    omlx_gb: float = 0.0,
    host_reserve_gb: float = 16.0,
) -> tuple[bool, str]:
    """Check whether booting the VM at `vm_mem_gb` fits comfortably on the Mac host."""
    projected = vm_mem_gb + omlx_gb + host_reserve_gb
    headroom = host_total_gb - projected
    if headroom < 0:
        return (
            False,
            f"VM ({vm_mem_gb:.0f} GiB) + oMLX ({omlx_gb:.1f} GiB) + host reserve ({host_reserve_gb:.0f} GiB) = "
            f"{projected:.1f} GiB exceeds {host_total_gb:.0f} GiB host RAM by {-headroom:.1f} GiB. "
            "Use a smaller --profile, unload an idle oMLX model, or pass --force.",
        )
    return (
        True,
        f"fits: VM {vm_mem_gb:.0f} GiB + oMLX {omlx_gb:.1f} GiB + reserve {host_reserve_gb:.0f} GiB "
        f"= {projected:.1f} / {host_total_gb:.0f} GiB ({headroom:.1f} GiB spare)",
    )


def host_total_ram_gb() -> float:
    """Total physical memory on macOS in GiB (0.0 if unavailable)."""
    try:
        out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=5).strip()
        return int(out) / (1024 ** 3)
    except Exception:
        return 0.0


def omlx_loaded_memory(health_url: str) -> dict[str, Any] | None:
    """Query local oMLX /health for loaded model memory, or None if unreachable."""
    if not health_url:
        return None
    headers: dict[str, str] = {}
    key_file = Path.home() / ".config" / "opencode" / "omlx.key"
    if key_file.is_file():
        key = key_file.read_text(encoding="utf-8").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
    try:
        req = urllib.request.Request(health_url, headers=headers)
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        pool = data.get("engine_pool") or {}
        mem_bytes = float(pool.get("current_model_memory") or 0.0)
        return {
            "loaded_count": int(pool.get("loaded_count") or 0),
            "memory_gb": mem_bytes / (1024 ** 3),
            "default_model": data.get("default_model"),
        }
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _require_prlctl() -> str:
    exe = shutil.which("prlctl")
    if not exe:
        raise SystemExit("prlctl not found in PATH (Parallels Desktop CLI is required on macOS).")
    return exe


def _prlctl(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess[str]:
    exe = _require_prlctl()
    return subprocess.run(
        [exe, *args],
        text=True,
        capture_output=capture,
        check=check,
    )


def vm_info(vm_name: str) -> dict[str, Any]:
    res = _prlctl("list", "-i", vm_name)
    return parse_vm_info(res.stdout)


def wait_guest_ready(vm_name: str, timeout_s: float = 120.0) -> bool:
    """Wait until Parallels guest tools accept `prlctl exec`."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        res = _prlctl("exec", vm_name, "cmd.exe", "/c", "echo READY", check=False)
        if res.returncode == 0 and "READY" in (res.stdout or ""):
            return True
        time.sleep(2.0)
    return False


def guest_has_active_solidworks(vm_name: str) -> tuple[bool, str]:
    """Return (active, detail) if SolidWorks or Simulation solvers are running inside the VM."""
    ps = (
        "$p = Get-Process -Name SLDWORKS,cwanalysisproc,star -ErrorAction SilentlyContinue; "
        "if ($p) { ($p | ForEach-Object { $_.Name + ':' + $_.Id }) -join ', ' }"
    )
    res = _prlctl("exec", vm_name, "powershell.exe", "-NoProfile", "-Command", ps, check=False)
    if res.returncode != 0:
        return False, ""
    detail = (res.stdout or "").strip()
    return bool(detail), detail


# ---- CLI commands ---------------------------------------------------------------------------------------

def cmd_lease(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    leases_dir = vm_leases_dir_from_config(cfg)
    default_ttl = float(cfg["vm"].get("lease_ttl_s", 900.0))
    if args.lease_cmd == "acquire":
        data = acquire_lease(
            leases_dir,
            args.lease_id,
            thread_id=args.thread_id,
            harness=args.harness,
            model=args.model,
            profile=args.profile,
            task=args.task,
            ttl_s=args.ttl_s if args.ttl_s is not None else default_ttl,
            pid=args.pid,
        )
        print(json.dumps(data, indent=2))
        return 0
    if args.lease_cmd == "beat":
        data = beat_lease(leases_dir, args.lease_id, task=args.task, ttl_s=args.ttl_s)
        print(f"refreshed {data['lease_id']} (thread={data['thread_id']}, ttl={data['ttl_s']:.0f}s)")
        return 0
    if args.lease_cmd == "release":
        ok = release_lease(leases_dir, args.lease_id)
        print(f"released {args.lease_id}" if ok else f"no lease named {args.lease_id}")
        return 0
    if args.lease_cmd == "list":
        leases = load_leases(leases_dir)
        print(f"Lease dir: {leases_dir}")
        if not leases:
            print("  (no leases)")
            return 0
        for lease in leases:
            state, reason = lease_status_info(lease)
            print(format_lease_line(lease, state, reason))
        return 0
    if args.lease_cmd == "prune":
        removed = prune_leases(leases_dir)
        print(f"pruned {len(removed)} stale lease(s): {', '.join(removed)}" if removed else "no stale leases to prune")
        return 0
    return 2


def cmd_status(cfg: dict[str, Any], vm_name: str) -> int:
    info = vm_info(vm_name)
    host_gb = host_total_ram_gb()
    omlx = omlx_loaded_memory(cfg["vm"].get("omlx_health_url", ""))
    leases_dir = vm_leases_dir_from_config(cfg)
    mem_gb = (info["mem_mb"] or 0) / 1024.0
    print(f"VM:        {info['name'] or vm_name} ({info['id'] or '?'})")
    print(f"State:     {info['state']}")
    print(f"Resources: {mem_gb:.1f} GiB RAM, {info['cpus'] or '?'} CPUs")
    if info["ips"]:
        print(f"IPs:       {', '.join(info['ips'])}")
    if host_gb > 0:
        print(f"Host RAM:  {host_gb:.1f} GiB total")
    if omlx is not None:
        print(f"oMLX pool: {omlx['memory_gb']:.1f} GiB ({omlx['loaded_count']} model(s) loaded)")
    if host_gb > 0:
        ok, msg = check_memory_fit(
            mem_gb,
            host_gb,
            omlx["memory_gb"] if omlx else 0.0,
            float(cfg["vm"].get("host_reserve_gb", 16.0)),
        )
        print(f"Budget:    {'OK' if ok else 'TIGHT'} - {msg}")
    if info["state"] == "running":
        active, detail = guest_has_active_solidworks(vm_name)
        print(f"SolidWorks:{' ACTIVE (' + detail + ')' if active else ' none running'}")
    leases = load_leases(leases_dir)
    print(f"\nVM Leases ({leases_dir}):")
    if not leases:
        print("  (none)")
    else:
        for lease in leases:
            state, reason = lease_status_info(lease)
            print(format_lease_line(lease, state, reason))
    print("\nProfiles:")
    for pname, p in cfg["vm"]["profiles"].items():
        print(f"  {pname:8s} {p['mem_gb']:2d} GiB / {p['cpus']:2d} CPUs  - {p.get('description', '')}")
    return 0


def cmd_start(cfg: dict[str, Any], vm_name: str, args: argparse.Namespace) -> int:
    info = vm_info(vm_name)
    profiles = cfg["vm"]["profiles"]
    leases_dir = vm_leases_dir_from_config(cfg)

    if args.lease:
        acquire_lease(
            leases_dir,
            args.lease,
            thread_id=args.thread_id or "",
            harness=args.harness,
            model=args.model,
            profile=args.profile or "",
            task=args.task,
            ttl_s=args.ttl_s if args.ttl_s is not None else float(cfg["vm"].get("lease_ttl_s", 900.0)),
        )
        print(f"Acquired VM lease {args.lease!r} (thread={args.thread_id}).", flush=True)

    target_mem_gb: int | None = args.mem_gb
    target_cpus: int | None = args.cpus
    if args.profile:
        if args.profile not in profiles:
            raise SystemExit(f"Unknown profile {args.profile!r}; choose from: {', '.join(profiles)}")
        prof = profiles[args.profile]
        if target_mem_gb is None:
            target_mem_gb = int(prof["mem_gb"])
        if target_cpus is None:
            target_cpus = int(prof["cpus"])

    effective_mem_gb = float(target_mem_gb) if target_mem_gb is not None else (info["mem_mb"] or 0) / 1024.0
    host_gb = host_total_ram_gb()
    omlx = omlx_loaded_memory(cfg["vm"].get("omlx_health_url", ""))
    if host_gb > 0 and info["state"] != "running":
        ok, msg = check_memory_fit(
            effective_mem_gb,
            host_gb,
            omlx["memory_gb"] if omlx else 0.0,
            float(cfg["vm"].get("host_reserve_gb", 16.0)),
        )
        if not ok and not args.force:
            raise SystemExit(f"Refusing to start VM: {msg}")
        print(f"Memory check: {msg}", flush=True)

    if info["state"] == "running":
        if target_mem_gb is not None or target_cpus is not None:
            cur_gb = (info["mem_mb"] or 0) / 1024.0
            print(
                f"VM is already running ({cur_gb:.0f} GiB / {info['cpus']} CPUs); "
                "stop it first to resize RAM/CPUs.",
                flush=True,
            )
    else:
        if target_mem_gb is not None or target_cpus is not None:
            if info["state"] == "suspended":
                raise SystemExit("VM is suspended; cannot resize RAM/CPUs while suspended. Resume or stop it first.")
            set_args: list[str] = ["set", vm_name]
            if target_mem_gb is not None:
                set_args += ["--memsize", str(int(target_mem_gb) * 1024)]
            if target_cpus is not None:
                set_args += ["--cpus", str(int(target_cpus))]
            print(f"Sizing {vm_name}: mem={target_mem_gb} GiB, cpus={target_cpus}", flush=True)
            _prlctl(*set_args)
        print(f"Starting {vm_name}...", flush=True)
        _prlctl("start", vm_name)

    if args.wait:
        print(f"Waiting up to {args.wait_s:.0f}s for guest tools...", flush=True)
        if not wait_guest_ready(vm_name, timeout_s=args.wait_s):
            raise SystemExit(f"Timed out after {args.wait_s:.0f}s waiting for Parallels guest tools in {vm_name}.")
        print(f"{vm_name} is ready.", flush=True)
    return 0


def cmd_exec(cfg: dict[str, Any], vm_name: str, args: argparse.Namespace) -> int:
    leases_dir = vm_leases_dir_from_config(cfg)
    _require_and_beat_lease(leases_dir, args.lease, allow_no_lease=args.no_lease)
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise SystemExit("Provide a command to execute after `--`.")
    exe = _require_prlctl()
    full_cmd = [exe, "exec", vm_name, "--current-user"]
    if args.cwd:
        full_cmd += ["--cwd", args.cwd]
    full_cmd += cmd
    res = subprocess.run(full_cmd)
    return int(res.returncode)


def cmd_stop(cfg: dict[str, Any], vm_name: str, args: argparse.Namespace) -> int:
    leases_dir = vm_leases_dir_from_config(cfg)
    if not args.force:
        blockers = active_blocking_leases(leases_dir, ignore_lease_id=args.release_lease)
        if blockers:
            lines = [
                f"Refusing to stop {vm_name}: {len(blockers)} active VM lease(s) still held:",
                *[format_lease_line(lease, "broken" if lease.get("broken") else "active", reason)
                  for lease, reason in blockers],
                "Verify each holder's thread_id (e.g. via t3_thread_read) before waiting or passing --force.",
            ]
            raise SystemExit("\n".join(lines))

    info = vm_info(vm_name)
    if info["state"] == "stopped":
        if args.release_lease:
            release_lease(leases_dir, args.release_lease)
        print(f"{vm_name} is already stopped.")
        return 0
    if info["state"] == "running" and not args.force:
        active, detail = guest_has_active_solidworks(vm_name)
        if active:
            raise SystemExit(
                f"Refusing to stop {vm_name}: active SolidWorks/solver process(es): {detail}. "
                "Wait for it to finish or pass --force."
            )
    if args.release_lease:
        release_lease(leases_dir, args.release_lease)
    action = "suspend" if args.suspend else "stop"
    print(f"{'Suspending' if args.suspend else 'Stopping'} {vm_name}...", flush=True)
    _prlctl(action, vm_name)
    print(f"{vm_name} {action} complete.")
    return 0


def cmd_selftest(cfg: dict[str, Any], vm_name: str, args: argparse.Namespace) -> int:
    leases_dir = vm_leases_dir_from_config(cfg)
    _require_and_beat_lease(leases_dir, args.lease, allow_no_lease=args.no_lease)
    info = vm_info(vm_name)
    if info["state"] != "running":
        raise SystemExit(f"{vm_name} is {info['state']}. Start it first with: python3 pc/vm.py start --profile model")
    share = args.repo_path or cfg["vm"]["host_repo_share"]
    exe = _require_prlctl()
    test_args = " ".join(args.tests)
    ps_cmd = f"Set-Location '{share}'; python solidworks/selftest.py {test_args}".strip()
    full_cmd = [exe, "exec", vm_name, "--current-user", "powershell.exe", "-NoProfile", "-Command", ps_cmd]
    res = subprocess.run(full_cmd)
    return int(res.returncode)


def main(argv: list[str] | None = None) -> int:
    cfg = load_config()
    parser = argparse.ArgumentParser(description="Parallels Windows CAD VM helper (joey-vm)")
    parser.add_argument("--vm", default=cfg["vm"]["name"], help="Parallels VM name (default from cad_daddy.toml)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show VM state, host/oMLX RAM budget, active leases, and SolidWorks activity")

    p_lease = sub.add_parser("lease", help="Manage mandatory VM leases (shared between macOS and joey-vm)")
    lsub = p_lease.add_subparsers(dest="lease_cmd", required=True)
    p_la = lsub.add_parser("acquire", help="Acquire or refresh a VM lease with your thread/session identity")
    p_la.add_argument("lease_id", help="Short unique lease name (e.g. left-arm-fea or session slug)")
    p_la.add_argument("--thread-id", required=True, help="Originating T3 Code thread ID or harness session ID")
    p_la.add_argument("--harness", default="t3-code", help="Originating harness (t3-code, claude-code, codex, pi, antigravity)")
    p_la.add_argument("--model", default="", help="Model name holding the lease")
    p_la.add_argument("--profile", default="", help="VM profile needed (slice, model, fea, heavy)")
    p_la.add_argument("--task", default="", help="Brief description of current VM work")
    p_la.add_argument("--ttl-s", type=float, default=None, help="Lease TTL in seconds before expiring if unrefreshed")
    p_la.add_argument("--pid", type=int, default=None, help="Optional long-lived local PID on this host")

    p_lb = lsub.add_parser("beat", help="Refresh an active VM lease heartbeat")
    p_lb.add_argument("lease_id")
    p_lb.add_argument("--task", default=None, help="Updated task description")
    p_lb.add_argument("--ttl-s", type=float, default=None, help="Updated TTL in seconds")

    p_lr = lsub.add_parser("release", help="Release a VM lease when finished")
    p_lr.add_argument("lease_id")

    lsub.add_parser("list", help="List all VM leases and whether each is active or stale")
    lsub.add_parser("prune", help="Delete expired or dead-PID leases")

    p_start = sub.add_parser("start", help="Size (if stopped) and start the VM")
    p_start.add_argument("--profile", choices=sorted(cfg["vm"]["profiles"]), help="Preset RAM/CPU profile")
    p_start.add_argument("--mem-gb", type=int, help="Explicit VM RAM in GiB (overrides profile)")
    p_start.add_argument("--cpus", type=int, help="Explicit VM vCPU count (overrides profile)")
    p_start.add_argument("--lease", help="Acquire this lease ID before starting")
    p_start.add_argument("--thread-id", help="Thread/session ID (required when --lease is given)")
    p_start.add_argument("--harness", default="t3-code", help="Originating harness when acquiring a lease")
    p_start.add_argument("--model", default="", help="Model name when acquiring a lease")
    p_start.add_argument("--task", default="", help="Task description when acquiring a lease")
    p_start.add_argument("--ttl-s", type=float, default=None, help="Lease TTL in seconds")
    p_start.add_argument("--force", action="store_true", help="Ignore host RAM budget warning")
    p_start.add_argument("--no-wait", dest="wait", action="store_false", default=True, help="Do not wait for guest tools")
    p_start.add_argument("--wait-s", type=float, default=120.0, help="Guest-ready wait timeout in seconds")

    p_exec = sub.add_parser("exec", help="Run a command inside the VM (requires active --lease)")
    p_exec.add_argument("--lease", help="Active VM lease ID (or set CAD_VM_LEASE); auto-refreshes heartbeat")
    p_exec.add_argument("--no-lease", action="store_true", help="Manual human diagnostic override only")
    p_exec.add_argument("--cwd", help="Working directory inside Windows (e.g. Z:\\code\\cad-daddy)")
    p_exec.add_argument("command", nargs=argparse.REMAINDER, help="Command to run (prefix with --)")

    p_stop = sub.add_parser("stop", help="Safely stop or suspend the VM (refuses if leases or SolidWorks are active)")
    p_stop.add_argument("--release-lease", help="Release your own lease ID if no other leases block shutdown")
    p_stop.add_argument("--suspend", action="store_true", help="Suspend instead of shutting down")
    p_stop.add_argument("--force", action="store_true", help="Stop even if leases or SolidWorks are active")

    p_st = sub.add_parser("selftest", help="Run solidworks/selftest.py inside the VM (requires active --lease)")
    p_st.add_argument("--lease", help="Active VM lease ID (or set CAD_VM_LEASE); auto-refreshes heartbeat")
    p_st.add_argument("--no-lease", action="store_true", help="Manual human diagnostic override only")
    p_st.add_argument("--repo-path", help="Windows path to cad-daddy inside the VM")
    p_st.add_argument("tests", nargs="*", help="Optional subset of selftest names (e.g. model beam)")

    args = parser.parse_args(argv)
    if args.cmd == "lease":
        return cmd_lease(cfg, args)
    if args.cmd == "status":
        return cmd_status(cfg, args.vm)
    if args.cmd == "start":
        return cmd_start(cfg, args.vm, args)
    if args.cmd == "exec":
        return cmd_exec(cfg, args.vm, args)
    if args.cmd == "stop":
        return cmd_stop(cfg, args.vm, args)
    if args.cmd == "selftest":
        return cmd_selftest(cfg, args.vm, args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
