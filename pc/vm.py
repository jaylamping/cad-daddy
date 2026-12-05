"""Manage the local Parallels Windows CAD VM (joey-vm) and mandatory agent leases.

    python pc/vm.py status
    python pc/vm.py lease acquire <id> --thread-id <tid> [--harness t3-code] [--model M] [--profile model] [--task "..."]
    python pc/vm.py lease beat <id> --token <tok> [--task "..."]
    python pc/vm.py lease release <id> --token <tok>
    python pc/vm.py lease list
    python pc/vm.py lease prune
    python pc/vm.py start [--profile slice|model|fea|heavy] [--lease <id> --thread-id <tid> ...]
    python pc/vm.py exec --lease <id> --token <tok> [--cwd WIN_DIR] -- <command...>
    python pc/vm.py selftest --lease <id> --token <tok> [stepin|model|beam|...]
    python pc/vm.py stop [--release-lease <id> --token <tok>] [--suspend] [--force]

MANDATORY LEASE PROTOCOL:
  Every agent interacting with joey-vm MUST acquire and maintain an active lease in the shared lease
  folder (macOS: ~/.cad-daddy/vm-leases <-> joey-vm: Z:\\.cad-daddy\\vm-leases). All lease mutations
  and shutdown admission are serialized under a mutex, guarded by an opaque `owner_token` and monotonic
  `generation`, and audited to `lease-history.jsonl`. Expired leases cannot be silently revived by beat.
  Shutdown enters a `draining` state before probing the guest, and an unreachable guest probe returns
  `unknown` and blocks ordinary shutdown.

Stdlib only; `lease` subcommands work on both macOS and Windows. VM lifecycle wraps `prlctl` on macOS.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_PC_DIR = Path(__file__).resolve().parent
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))
from config import guest_repo_share_from_config, load_config, logs_dir_from_config, vm_leases_dir_from_config  # noqa: E402

LEASE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MUTEX_NAME = ".leases.mutex"
DRAIN_NAME = ".draining.json"
HISTORY_NAME = "lease-history.jsonl"
MUTEX_WAIT_S = 5.0
MUTEX_STALE_S = 30.0
MAX_LEASE_TTL_S = 86400.0  # 24 h hard cap to prevent permanent leases


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _verify_lease_token(lease: dict[str, Any], provided_token: str | None) -> bool:
    if not provided_token:
        return False
    stored_hash = lease.get("owner_token_sha256")
    if isinstance(stored_hash, str) and stored_hash:
        return hmac.compare_digest(_token_hash(provided_token), stored_hash)
    # Backward compatibility for pre-hardening lease files storing plaintext owner_token
    legacy = lease.get("owner_token")
    if isinstance(legacy, str) and legacy:
        return hmac.compare_digest(provided_token, legacy)
    return False


def _validate_ttl(ttl_s: float) -> float:
    val = float(ttl_s)
    if not math.isfinite(val) or val <= 0 or val > MAX_LEASE_TTL_S:
        raise SystemExit(f"--ttl-s must be finite and between 1 and {int(MAX_LEASE_TTL_S)} seconds, got {ttl_s!r}")
    return val


# ---- VM lease registry (serialized, tokenized, shared macOS <-> joey-vm) --------------------------------

def _validate_lease_id(lease_id: str) -> str:
    if not LEASE_NAME_RE.fullmatch(lease_id):
        raise SystemExit(
            f"Invalid lease id {lease_id!r}: use 1-64 chars of lowercase letters, digits, '.', '_' or '-'."
        )
    return lease_id


def _lease_file(leases_dir: Path, lease_id: str) -> Path:
    return leases_dir / f"{_validate_lease_id(lease_id)}.json"


def _pid_alive_on_this_host(pid: int | None) -> bool | None:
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


@contextmanager
def _lease_mutex(leases_dir: Path, wait_s: float = MUTEX_WAIT_S) -> Iterator[None]:
    """Serialize all lease and drain-state mutations."""
    leases_dir.mkdir(parents=True, exist_ok=True)
    guard = leases_dir / MUTEX_NAME
    token = f"{_current_host_tag()}:{os.getpid()}:{secrets.token_hex(8)}"
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fd = os.open(guard, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            break
        except FileExistsError:
            try:
                age = time.time() - guard.stat().st_mtime
                if age > MUTEX_STALE_S:
                    guard.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise SystemExit(
                    f"Lease mutex {guard} held for over {wait_s:.0f}s; check for a stuck pc/vm.py process."
                ) from None
            time.sleep(0.05)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    try:
        yield
    finally:
        try:
            mine = guard.read_text(encoding="utf-8") == token
        except OSError:
            mine = False
        if mine:
            guard.unlink(missing_ok=True)


def _append_history(leases_dir: Path, event: str, payload: dict[str, Any], *, now: float | None = None) -> None:
    try:
        leases_dir.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": time.time() if now is None else now,
            "event": event,
            "host": _current_host_tag(),
            **{k: v for k, v in payload.items() if k != "owner_token"},
        }
        with open(leases_dir / HISTORY_NAME, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def _write_lease_atomic(leases_dir: Path, data: dict[str, Any]) -> Path:
    leases_dir.mkdir(parents=True, exist_ok=True)
    target = _lease_file(leases_dir, data["lease_id"])
    tmp = leases_dir / f".{data['lease_id']}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def _drain_file(leases_dir: Path) -> Path:
    return leases_dir / DRAIN_NAME


def read_drain_state(leases_dir: Path) -> dict[str, Any] | None:
    p = _drain_file(leases_dir)
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {"raw": True}
    except (OSError, ValueError):
        return {"broken": True, "file": str(p)}


def _set_drain(leases_dir: Path, reason: str, *, now: float | None = None, force: bool = False) -> dict[str, Any]:
    existing = read_drain_state(leases_dir)
    if existing is not None and not force:
        raise SystemExit(
            f"Refusing to enter drain: VM is already draining ({existing.get('reason', 'stop')} by pid={existing.get('pid')})."
        )
    data = {
        "draining": True,
        "drain_token": secrets.token_hex(12),
        "host": _current_host_tag(),
        "pid": os.getpid(),
        "started_at": time.time() if now is None else now,
        "reason": reason,
    }
    p = _drain_file(leases_dir)
    tmp = leases_dir / f".draining.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    _append_history(leases_dir, "drain_start", {k: v for k, v in data.items() if k != "drain_token"}, now=now)
    return data


def _clear_drain(leases_dir: Path, *, drain_token: str | None = None, now: float | None = None) -> None:
    p = _drain_file(leases_dir)
    if not p.exists():
        return
    if drain_token is not None:
        cur = read_drain_state(leases_dir)
        if cur and cur.get("drain_token") and cur.get("drain_token") != drain_token:
            return
    p.unlink(missing_ok=True)
    _append_history(leases_dir, "drain_end", {"pid": os.getpid()}, now=now)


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
        if f.name.startswith("."):
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(d, dict) or not d.get("lease_id") or not isinstance(d.get("heartbeat_at"), (int, float)):
                raise ValueError("missing lease_id or heartbeat_at")
            out.append(d)
        except (OSError, ValueError):
            out.append({"lease_id": f.stem, "broken": True, "file": str(f), "heartbeat_at": 0.0})
    return out


def _read_single_lease(leases_dir: Path, lease_id: str) -> dict[str, Any] | None:
    f = _lease_file(leases_dir, lease_id)
    if not f.is_file():
        return None
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or not d.get("lease_id"):
            return {"lease_id": lease_id, "broken": True, "file": str(f), "heartbeat_at": 0.0}
        return d
    except (OSError, ValueError):
        return {"lease_id": lease_id, "broken": True, "file": str(f), "heartbeat_at": 0.0}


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
    owner_token: str | None = None,
    now: float | None = None,
    this_host: str | None = None,
    pid_check=_pid_alive_on_this_host,
) -> dict[str, Any]:
    _validate_lease_id(lease_id)
    if not thread_id or not thread_id.strip():
        raise SystemExit("--thread-id is required when acquiring a VM lease (e.g. your thread or session ID).")
    ttl_val = _validate_ttl(ttl_s)

    with _lease_mutex(leases_dir):
        drain = read_drain_state(leases_dir)
        if drain is not None:
            raise SystemExit(
                f"Refusing to acquire VM lease {lease_id!r}: VM is currently draining for shutdown ({drain.get('reason', 'stop')})."
            )
        t = time.time() if now is None else now
        existing = _read_single_lease(leases_dir, lease_id)
        gen = 1
        token = secrets.token_hex(16)
        same_owner = False
        if existing is not None:
            state, reason = lease_status_info(existing, now=t, this_host=this_host, pid_check=pid_check)
            if state == "broken":
                raise SystemExit(f"Lease file {existing['file']} is unreadable; inspect or prune before acquiring.")
            if state == "active":
                if not _verify_lease_token(existing, owner_token):
                    raise SystemExit(
                        f"Refusing to overwrite active VM lease {lease_id!r}: held by "
                        f"{existing.get('harness')} thread={existing.get('thread_id')} ({reason}). "
                        "Use a distinct lease ID or pass the holder's --token to refresh."
                    )
                gen = int(existing.get("generation", 1))
                token = str(owner_token)
                same_owner = True
            else:
                gen = int(existing.get("generation", 1)) + 1

        stored: dict[str, Any] = {
            "lease_id": lease_id,
            "generation": gen,
            "owner_token_sha256": _token_hash(token),
            "harness": harness.strip() or "unknown",
            "thread_id": thread_id.strip(),
            "model": model.strip(),
            "host": _current_host_tag() if this_host is None else this_host,
            "pid": pid,
            "profile": profile.strip(),
            "task": task.strip(),
            "started_at": existing["started_at"] if (existing and same_owner) else t,
            "heartbeat_at": t,
            "ttl_s": ttl_val,
        }
        _write_lease_atomic(leases_dir, stored)
        _append_history(leases_dir, "acquire", stored, now=t)
        return {**stored, "owner_token": token}


def beat_lease(
    leases_dir: Path,
    lease_id: str,
    *,
    owner_token: str,
    expected_generation: int | None = None,
    task: str | None = None,
    ttl_s: float | None = None,
    allow_during_drain: bool = False,
    now: float | None = None,
    this_host: str | None = None,
    pid_check=_pid_alive_on_this_host,
) -> dict[str, Any]:
    _validate_lease_id(lease_id)
    if not owner_token:
        raise SystemExit("--token (or CAD_VM_LEASE_TOKEN) is required to beat a VM lease.")
    with _lease_mutex(leases_dir):
        if not allow_during_drain:
            drain = read_drain_state(leases_dir)
            if drain is not None:
                raise SystemExit(
                    f"Refusing to admit/beat VM lease {lease_id!r}: VM is currently draining for shutdown ({drain.get('reason', 'stop')})."
                )
        existing = _read_single_lease(leases_dir, lease_id)
        if existing is None:
            raise SystemExit(
                f"No VM lease {lease_id!r} in {leases_dir}. Acquire one first:\n"
                f"  cad vm lease acquire {lease_id} --thread-id <your-thread-id> --harness <harness> --task \"...\""
            )
        t = time.time() if now is None else now
        state, reason = lease_status_info(existing, now=t, this_host=this_host, pid_check=pid_check)
        if state == "broken":
            raise SystemExit(f"Lease file {existing['file']} is unreadable; re-acquire or prune it.")
        if not _verify_lease_token(existing, owner_token):
            raise SystemExit(
                f"Refusing to beat VM lease {lease_id!r}: owner token mismatch "
                f"(current holder: {existing.get('harness')} thread={existing.get('thread_id')} gen={existing.get('generation')})."
            )
        if expected_generation is not None and int(existing.get("generation", 0)) != int(expected_generation):
            raise SystemExit(
                f"Refusing to beat VM lease {lease_id!r}: generation {expected_generation} is obsolete "
                f"(current generation is {existing.get('generation')})."
            )
        if state == "stale":
            raise SystemExit(
                f"Refusing to revive stale VM lease {lease_id!r} ({reason}). Re-acquire a new lease generation first."
            )
        existing["heartbeat_at"] = t
        if task is not None:
            existing["task"] = task.strip()
        if ttl_s is not None:
            existing["ttl_s"] = _validate_ttl(ttl_s)
        _write_lease_atomic(leases_dir, existing)
        _append_history(leases_dir, "beat", existing, now=t)
        return existing


def release_lease(
    leases_dir: Path,
    lease_id: str,
    *,
    owner_token: str | None = None,
    force: bool = False,
    now: float | None = None,
) -> bool:
    _validate_lease_id(lease_id)
    with _lease_mutex(leases_dir):
        existing = _read_single_lease(leases_dir, lease_id)
        if existing is None:
            return False
        if not force:
            if not _verify_lease_token(existing, owner_token):
                raise SystemExit(
                    f"Refusing to release VM lease {lease_id!r}: owner token mismatch "
                    "(pass matching --token / CAD_VM_LEASE_TOKEN, or --force)."
                )
        _lease_file(leases_dir, lease_id).unlink(missing_ok=True)
        _append_history(leases_dir, "release", {"lease_id": lease_id, "generation": existing.get("generation"), "forced": force}, now=now)
        return True


def prune_leases(
    leases_dir: Path,
    *,
    now: float | None = None,
    this_host: str | None = None,
    pid_check=_pid_alive_on_this_host,
) -> list[str]:
    removed: list[str] = []
    with _lease_mutex(leases_dir):
        t = time.time() if now is None else now
        for lease in load_leases(leases_dir):
            state, reason = lease_status_info(lease, now=t, this_host=this_host, pid_check=pid_check)
            if state in ("stale", "broken"):
                p = Path(lease["file"]) if lease.get("broken") else _lease_file(leases_dir, lease["lease_id"])
                p.unlink(missing_ok=True)
                removed.append(lease["lease_id"])
                _append_history(leases_dir, "prune", {"lease_id": lease["lease_id"], "generation": lease.get("generation"), "reason": reason}, now=t)
    return removed


def active_blocking_leases(
    leases_dir: Path,
    *,
    ignore_lease_id: str | None = None,
    ignore_owner_token: str | None = None,
    now: float | None = None,
    this_host: str | None = None,
    pid_check=_pid_alive_on_this_host,
) -> list[tuple[dict[str, Any], str]]:
    blockers: list[tuple[dict[str, Any], str]] = []
    for lease in load_leases(leases_dir):
        if ignore_lease_id and lease.get("lease_id") == ignore_lease_id:
            if _verify_lease_token(lease, ignore_owner_token):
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
    gen = lease.get("generation", 1)
    model = f" ({lease['model']})" if lease.get("model") else ""
    prof = f" [{lease['profile']}]" if lease.get("profile") else ""
    task = f" - {lease['task']}" if lease.get("task") else ""
    return f"  [{state.upper():6s}] {lid:20s} gen={gen} {harness}{model} thread={tid}{prof} | {reason}{task}"


def _resolve_lease_creds(lease_id: str | None, token: str | None) -> tuple[str, str]:
    lid = (lease_id or os.environ.get("CAD_VM_LEASE", "")).strip()
    tok = (token or os.environ.get("CAD_VM_LEASE_TOKEN", "")).strip()
    return lid, tok


def _require_and_beat_lease(
    leases_dir: Path,
    lease_id: str | None,
    owner_token: str | None,
    *,
    allow_no_lease: bool,
    now: float | None = None,
) -> tuple[str, str] | None:
    if allow_no_lease:
        return None
    lid, tok = _resolve_lease_creds(lease_id, owner_token)
    if not lid or not tok:
        raise SystemExit(
            "Refusing to run in the CAD VM without an active VM lease and owner token.\n"
            "Every agent interacting with the VM MUST acquire and maintain a lease:\n"
            "  cad vm lease acquire <lease-id> --thread-id <your-thread-id> --harness t3-code --task \"...\"\n"
            "Then pass `--lease <lease-id> --token <owner_token>` (or set CAD_VM_LEASE and CAD_VM_LEASE_TOKEN)."
        )
    beat_lease(leases_dir, lid, owner_token=tok, now=now)
    return lid, tok


# ---- Parallels VM inspection & host memory budget -------------------------------------------------------

def parse_vm_info(text: str) -> dict[str, Any]:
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
    *,
    omlx_known: bool = True,
    omlx_configured: bool = True,
) -> tuple[bool, str]:
    projected = vm_mem_gb + omlx_gb + host_reserve_gb
    headroom = host_total_gb - projected
    if not omlx_configured:
        extra = ""
    elif omlx_known:
        extra = f" + local LLM {omlx_gb:.1f} GiB"
    else:
        extra = " + local LLM unreachable (assumed 0 GiB)"
    if headroom < 0:
        return (
            False,
            f"VM ({vm_mem_gb:.0f} GiB){extra} + host reserve ({host_reserve_gb:.0f} GiB) = "
            f"{projected:.1f} GiB exceeds {host_total_gb:.0f} GiB host RAM by {-headroom:.1f} GiB. "
            "Use a smaller --profile, free host RAM, or pass --force.",
        )
    return (
        True,
        f"fits: VM {vm_mem_gb:.0f} GiB{extra} + reserve {host_reserve_gb:.0f} GiB "
        f"= {projected:.1f} / {host_total_gb:.0f} GiB ({headroom:.1f} GiB spare)",
    )


def host_total_ram_gb() -> float:
    try:
        out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=5).strip()
        return int(out) / (1024 ** 3)
    except Exception:
        return 0.0


def omlx_loaded_memory(health_url: str, key_file: str = "") -> dict[str, Any] | None:
    if not health_url:
        return None
    headers: dict[str, str] = {}
    if key_file:
        kf = Path(key_file).expanduser()
        if kf.is_file():
            key = kf.read_text(encoding="utf-8").strip()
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


_TRANSIENT_PRLCTL_EXEC_ERRORS = ("PrlJob_GetResult", "PrlJob_GetRetCode")


def _prlctl(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess[str]:
    exe = _require_prlctl()
    max_attempts = 3
    for attempt in range(max_attempts):
        res = subprocess.run(
            [exe, *args],
            text=True,
            capture_output=capture,
            check=False,
        )
        if res.returncode == 0:
            return res
        combined = f"{res.stderr or ''}\n{res.stdout or ''}"
        # Parallels Desktop occasionally returns a transient SDK IPC error before launching the guest process.
        if (
            attempt + 1 < max_attempts
            and args
            and args[0] == "exec"
            and any(marker in combined for marker in _TRANSIENT_PRLCTL_EXEC_ERRORS)
        ):
            time.sleep(0.5 * (attempt + 1))
            continue
        if check:
            raise subprocess.CalledProcessError(res.returncode, [exe, *args], output=res.stdout, stderr=res.stderr)
        return res
    return res


def vm_info(vm_name: str) -> dict[str, Any]:
    res = _prlctl("list", "-i", vm_name, check=False)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"prlctl exit {res.returncode}").strip()
        raise SystemExit(f"Could not inspect Parallels VM {vm_name!r}: {err}")
    return parse_vm_info(res.stdout)


def _ps_encoded(script: str) -> list[str]:
    """Encode a PowerShell script as UTF-16LE base64 so prlctl exec never mangles quotes or spaces."""
    enc = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-EncodedCommand", enc]


def wait_guest_ready(vm_name: str, share_path: str = "Z:\\", timeout_s: float = 120.0) -> bool:
    """Wait until Parallels guest tools accept `--current-user` PowerShell and the host share is visible."""
    deadline = time.monotonic() + timeout_s
    safe_share = share_path.replace("'", "''")
    ps = f"if (Test-Path '{safe_share}') {{ Write-Output 'READY' }}; exit 0"
    while time.monotonic() < deadline:
        res = _prlctl("exec", vm_name, "--current-user", *_ps_encoded(ps), check=False)
        if res.returncode == 0 and "READY" in (res.stdout or ""):
            return True
        time.sleep(2.0)
    return False


def guest_solidworks_state(vm_name: str) -> tuple[str, str]:
    """Return ('active', detail), ('none', ''), or ('unknown', err) if the guest cannot be probed."""
    ps = (
        "$p = Get-Process -Name SLDWORKS,cwanalysisproc,star -ErrorAction SilentlyContinue; "
        "if ($p) { ($p | ForEach-Object { $_.Name + ':' + $_.Id }) -join ', ' }; "
        "exit 0"
    )
    try:
        res = _prlctl("exec", vm_name, "--current-user", *_ps_encoded(ps), check=False)
    except Exception as exc:
        return "unknown", str(exc)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"prlctl exit {res.returncode}").strip()
        return "unknown", err
    detail = (res.stdout or "").strip()
    return ("active", detail) if detail else ("none", "")


def build_exec_command(exe: str, vm_name: str, cmd: list[str], cwd: str | None = None) -> list[str]:
    """Build a `prlctl exec` command without using unsupported `--cwd` flag."""
    base = [exe, "exec", vm_name, "--current-user"]
    if not cwd:
        return base + cmd
    safe_cwd = cwd.replace("'", "''")
    if len(cmd) >= 3 and cmd[0].lower() in ("powershell", "powershell.exe") and "-command" in [c.lower() for c in cmd]:
        idx = [c.lower() for c in cmd].index("-command")
        if idx + 1 < len(cmd):
            trailing = " ".join(cmd[idx + 1 :])
            script = f"Set-Location -ErrorAction Stop '{safe_cwd}'; {trailing}"
            return base + _ps_encoded(script)
    quoted = " ".join("'" + a.replace("'", "''") + "'" for a in cmd)
    script = f"Set-Location -ErrorAction Stop '{safe_cwd}'; & {quoted}; exit $LASTEXITCODE"
    return base + _ps_encoded(script)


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
            owner_token=args.token or os.environ.get("CAD_VM_LEASE_TOKEN") or None,
        )
        print(json.dumps(data, indent=2))
        return 0
    if args.lease_cmd == "beat":
        tok = args.token or os.environ.get("CAD_VM_LEASE_TOKEN", "")
        data = beat_lease(
            leases_dir,
            args.lease_id,
            owner_token=tok,
            expected_generation=args.generation,
            task=args.task,
            ttl_s=args.ttl_s,
        )
        print(f"refreshed {data['lease_id']} (gen={data['generation']}, thread={data['thread_id']}, ttl={data['ttl_s']:.0f}s)")
        return 0
    if args.lease_cmd == "release":
        tok = args.token or os.environ.get("CAD_VM_LEASE_TOKEN", "")
        ok = release_lease(leases_dir, args.lease_id, owner_token=tok, force=args.force)
        print(f"released {args.lease_id}" if ok else f"no lease named {args.lease_id}")
        return 0
    if args.lease_cmd == "list":
        leases = load_leases(leases_dir)
        drain = read_drain_state(leases_dir)
        print(f"Lease dir: {leases_dir}")
        if drain:
            print(f"  [DRAINING] {drain}")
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
    omlx_url = str(cfg["vm"].get("omlx_health_url", "") or "").strip()
    omlx = omlx_loaded_memory(omlx_url, str(cfg["vm"].get("omlx_key_file", "") or ""))
    leases_dir = vm_leases_dir_from_config(cfg)
    mem_gb = (info["mem_mb"] or 0) / 1024.0
    print(f"VM:        {info['name'] or vm_name} ({info['id'] or '?'})")
    print(f"State:     {info['state']}")
    print(f"Resources: {mem_gb:.1f} GiB RAM, {info['cpus'] or '?'} CPUs")
    if info["ips"]:
        print(f"IPs:       {', '.join(info['ips'])}")
    if host_gb > 0:
        print(f"Host RAM:  {host_gb:.1f} GiB total")
    if omlx_url:
        if omlx is not None:
            print(f"Local LLM: {omlx['memory_gb']:.1f} GiB ({omlx['loaded_count']} model(s) loaded)")
        else:
            print("Local LLM: unreachable (not included in budget)")
    if host_gb > 0:
        ok, msg = check_memory_fit(
            mem_gb,
            host_gb,
            omlx["memory_gb"] if omlx else 0.0,
            float(cfg["vm"].get("host_reserve_gb", 16.0)),
            omlx_known=omlx is not None,
            omlx_configured=bool(omlx_url),
        )
        print(f"Budget:    {'OK' if ok else 'TIGHT'} - {msg}")
    if info["state"] == "running":
        sw_state, detail = guest_solidworks_state(vm_name)
        if sw_state == "active":
            print(f"SolidWorks: ACTIVE ({detail})")
        elif sw_state == "none":
            print("SolidWorks: none running")
        else:
            print(f"SolidWorks: UNKNOWN ({detail})")
    drain = read_drain_state(leases_dir)
    leases = load_leases(leases_dir)
    print(f"\nVM Leases ({leases_dir}):")
    if drain:
        print(f"  [DRAINING] {drain}")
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

    # If VM is already running at smaller RAM than requested, fail loudly unless --force.
    if info["state"] == "running" and target_mem_gb is not None:
        cur_gb = (info["mem_mb"] or 0) / 1024.0
        if cur_gb + 0.5 < float(target_mem_gb) and not args.force:
            raise SystemExit(
                f"VM {vm_name} is already running at {cur_gb:.0f} GiB RAM, which is below requested "
                f"{target_mem_gb} GiB ({args.profile or 'custom'}). Stop the VM safely first to resize, or pass --force."
            )

    host_gb = host_total_ram_gb()
    omlx_url = str(cfg["vm"].get("omlx_health_url", "") or "").strip()
    omlx = omlx_loaded_memory(omlx_url, str(cfg["vm"].get("omlx_key_file", "") or ""))
    effective_mem_gb = float(target_mem_gb) if target_mem_gb is not None else (info["mem_mb"] or 0) / 1024.0
    if host_gb > 0 and info["state"] != "running":
        ok, msg = check_memory_fit(
            effective_mem_gb,
            host_gb,
            omlx["memory_gb"] if omlx else 0.0,
            float(cfg["vm"].get("host_reserve_gb", 16.0)),
            omlx_known=omlx is not None,
            omlx_configured=bool(omlx_url),
        )
        if not ok and not args.force:
            raise SystemExit(f"Refusing to start VM: {msg}")
        print(f"Memory check: {msg}", flush=True)

    # Clear stale drain marker only when VM is stopped and we are starting fresh.
    if info["state"] == "stopped":
        with _lease_mutex(leases_dir):
            _clear_drain(leases_dir)

    if args.lease:
        lease_data = acquire_lease(
            leases_dir,
            args.lease,
            thread_id=args.thread_id or "",
            harness=args.harness,
            model=args.model,
            profile=args.profile or "",
            task=args.task,
            ttl_s=args.ttl_s if args.ttl_s is not None else float(cfg["vm"].get("lease_ttl_s", 900.0)),
            owner_token=args.token or os.environ.get("CAD_VM_LEASE_TOKEN") or None,
        )
        print(
            f"Acquired VM lease {args.lease!r} (gen={lease_data['generation']}, "
            f"token={lease_data['owner_token']}, thread={args.thread_id}).",
            flush=True,
        )

    if info["state"] == "running":
        cur_gb = (info["mem_mb"] or 0) / 1024.0
        print(f"VM is already running ({cur_gb:.0f} GiB / {info['cpus']} CPUs).", flush=True)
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
        share = guest_repo_share_from_config(cfg)
        print(f"Waiting up to {args.wait_s:.0f}s for guest tools + share ({share})...", flush=True)
        if not wait_guest_ready(vm_name, share_path=share, timeout_s=args.wait_s):
            raise SystemExit(
                f"Timed out after {args.wait_s:.0f}s waiting for Parallels guest tools and share {share} in {vm_name}."
            )
        print(f"{vm_name} is ready.", flush=True)
    return 0


def cmd_exec(cfg: dict[str, Any], vm_name: str, args: argparse.Namespace) -> int:
    leases_dir = vm_leases_dir_from_config(cfg)
    _require_and_beat_lease(leases_dir, args.lease, args.token, allow_no_lease=args.no_lease)
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise SystemExit("Provide a command to execute after `--`.")
    exe = _require_prlctl()
    full_cmd = build_exec_command(exe, vm_name, cmd, cwd=args.cwd)
    res = subprocess.run(full_cmd)
    return int(res.returncode)


def _active_detached_jobs(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    logs_dir = logs_dir_from_config(cfg)
    jroot = logs_dir / "jobs"
    if not jroot.is_dir():
        return []
    now = time.time()
    active: list[dict[str, Any]] = []
    for d in jroot.iterdir():
        mf = d / "manifest.json"
        if not mf.is_file():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("status") in ("queued", "running"):
            hb = float(data.get("heartbeat_at") or data.get("created_at") or 0.0)
            if now - hb < 600.0:
                active.append(data)
    return active


def cmd_stop(cfg: dict[str, Any], vm_name: str, args: argparse.Namespace) -> int:
    leases_dir = vm_leases_dir_from_config(cfg)
    rel_id = args.release_lease
    rel_tok = args.token or os.environ.get("CAD_VM_LEASE_TOKEN", "")
    drain_token: str | None = None

    # Phase 1: Atomically verify ownership, check blocking leases + running jobs, and enter draining state.
    with _lease_mutex(leases_dir):
        if not args.force:
            if rel_id:
                own = _read_single_lease(leases_dir, rel_id)
                if own is not None and not _verify_lease_token(own, rel_tok):
                    raise SystemExit(
                        f"Refusing to exempt/release VM lease {rel_id!r} without its matching --token."
                    )
            blockers = active_blocking_leases(
                leases_dir,
                ignore_lease_id=rel_id,
                ignore_owner_token=rel_tok if rel_id else None,
            )
            if blockers:
                lines = [
                    f"Refusing to stop {vm_name}: {len(blockers)} active VM lease(s) still held:",
                    *[format_lease_line(lease, "broken" if lease.get("broken") else "active", reason)
                      for lease, reason in blockers],
                    "Verify each holder's thread_id before waiting or passing --force.",
                ]
                raise SystemExit("\n".join(lines))
            running_jobs = _active_detached_jobs(cfg)
            if running_jobs:
                ids = ", ".join(str(j.get("job_id")) for j in running_jobs[:5])
                raise SystemExit(
                    f"Refusing to stop {vm_name}: {len(running_jobs)} active detached job(s) running ({ids}). "
                    "Wait or cancel them first, or pass --force."
                )
        drain_rec = _set_drain(leases_dir, reason="suspend" if args.suspend else "stop", force=args.force)
        drain_token = str(drain_rec.get("drain_token") or "")

    try:
        info = vm_info(vm_name)
        if info["state"] == "stopped":
            if rel_id:
                release_lease(leases_dir, rel_id, owner_token=rel_tok, force=args.force)
            print(f"{vm_name} is already stopped.")
            return 0
        if info["state"] == "running" and not args.force:
            sw_state, detail = guest_solidworks_state(vm_name)
            if sw_state == "active":
                raise SystemExit(
                    f"Refusing to stop {vm_name}: active SolidWorks/solver process(es): {detail}. "
                    "Wait for it to finish or pass --force."
                )
            if sw_state == "unknown":
                raise SystemExit(
                    f"Refusing to stop {vm_name}: could not verify guest SolidWorks state ({detail}). "
                    "Wait until guest tools respond or pass --force."
                )
        if rel_id:
            release_lease(leases_dir, rel_id, owner_token=rel_tok, force=args.force)
        action = "suspend" if args.suspend else "stop"
        print(f"{'Suspending' if args.suspend else 'Stopping'} {vm_name}...", flush=True)
        _prlctl(action, vm_name)
        print(f"{vm_name} {action} complete.")
        return 0
    finally:
        if drain_token is not None:
            with _lease_mutex(leases_dir):
                _clear_drain(leases_dir, drain_token=drain_token)


def cmd_selftest(cfg: dict[str, Any], vm_name: str, args: argparse.Namespace) -> int:
    leases_dir = vm_leases_dir_from_config(cfg)
    _require_and_beat_lease(leases_dir, args.lease, args.token, allow_no_lease=args.no_lease)
    info = vm_info(vm_name)
    if info["state"] != "running":
        raise SystemExit(f"{vm_name} is {info['state']}. Start it first with: python3 pc/vm.py start --profile model")
    share = args.repo_path or guest_repo_share_from_config(cfg)
    exe = _require_prlctl()
    full_cmd = build_exec_command(exe, vm_name, ["python", "solidworks/selftest.py", *args.tests], cwd=share)
    res = subprocess.run(full_cmd)
    return int(res.returncode)


def main(argv: list[str] | None = None) -> int:
    cfg = load_config()
    parser = argparse.ArgumentParser(description="Parallels Windows CAD VM helper")
    parser.add_argument("--vm", default=cfg["vm"]["name"], help="Parallels VM name (default from cad_daddy.toml)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show VM state, host RAM budget, active leases, and SolidWorks activity")

    p_lease = sub.add_parser("lease", help="Manage mandatory VM leases (shared between host and Windows VM)")
    lsub = p_lease.add_subparsers(dest="lease_cmd", required=True)
    p_la = lsub.add_parser("acquire", help="Acquire a VM lease with your thread/session identity (returns owner_token)")
    p_la.add_argument("lease_id", help="Short unique lease name (e.g. left-arm-fea or session slug)")
    p_la.add_argument("--thread-id", required=True, help="Originating T3 Code thread ID or harness session ID")
    p_la.add_argument("--harness", default="t3-code", help="Originating harness (t3-code, claude-code, codex, pi, antigravity)")
    p_la.add_argument("--model", default="", help="Model name holding the lease")
    p_la.add_argument("--profile", default="", help="VM profile needed (slice, model, fea, heavy)")
    p_la.add_argument("--task", default="", help="Brief description of current VM work")
    p_la.add_argument("--ttl-s", type=float, default=None, help="Lease TTL in seconds before expiring if unrefreshed")
    p_la.add_argument("--pid", type=int, default=None, help="Optional long-lived local PID on this host")
    p_la.add_argument("--token", default="", help="Existing owner_token if refreshing your own active lease")

    p_lb = lsub.add_parser("beat", help="Refresh an active VM lease heartbeat (refuses stale leases)")
    p_lb.add_argument("lease_id")
    p_lb.add_argument("--token", default="", help="Owner token returned by acquire (or set CAD_VM_LEASE_TOKEN)")
    p_lb.add_argument("--generation", type=int, default=None, help="Optional expected lease generation")
    p_lb.add_argument("--task", default=None, help="Updated task description")
    p_lb.add_argument("--ttl-s", type=float, default=None, help="Updated TTL in seconds")

    p_lr = lsub.add_parser("release", help="Release a VM lease when finished")
    p_lr.add_argument("lease_id")
    p_lr.add_argument("--token", default="", help="Owner token returned by acquire (or set CAD_VM_LEASE_TOKEN)")
    p_lr.add_argument("--force", action="store_true", help="Force-release without owner token")

    lsub.add_parser("list", help="List all VM leases and whether each is active or stale")
    lsub.add_parser("prune", help="Delete expired or dead-PID leases")

    p_start = sub.add_parser("start", help="Size (if stopped) and start the VM")
    p_start.add_argument("--profile", choices=sorted(cfg["vm"]["profiles"]), help="Preset RAM/CPU profile")
    p_start.add_argument("--mem-gb", type=int, help="Explicit VM RAM in GiB (overrides profile)")
    p_start.add_argument("--cpus", type=int, help="Explicit VM vCPU count (overrides profile)")
    p_start.add_argument("--lease", help="Acquire this lease ID before starting")
    p_start.add_argument("--thread-id", help="Thread/session ID (required when --lease is given)")
    p_start.add_argument("--token", default="", help="Existing owner_token if refreshing your own active lease")
    p_start.add_argument("--harness", default="t3-code", help="Originating harness when acquiring a lease")
    p_start.add_argument("--model", default="", help="Model name when acquiring a lease")
    p_start.add_argument("--task", default="", help="Task description when acquiring a lease")
    p_start.add_argument("--ttl-s", type=float, default=None, help="Lease TTL in seconds")
    p_start.add_argument("--force", action="store_true", help="Ignore host RAM budget or running-size mismatch")
    p_start.add_argument("--no-wait", dest="wait", action="store_false", default=True, help="Do not wait for guest tools")
    p_start.add_argument("--wait-s", type=float, default=120.0, help="Guest-ready wait timeout in seconds")

    p_exec = sub.add_parser("exec", help="Run a command inside the VM (requires active --lease and --token)")
    p_exec.add_argument("--lease", help="Active VM lease ID (or set CAD_VM_LEASE); auto-refreshes heartbeat")
    p_exec.add_argument("--token", default="", help="Owner token (or set CAD_VM_LEASE_TOKEN)")
    p_exec.add_argument("--no-lease", action="store_true", help="Manual human diagnostic override only")
    p_exec.add_argument("--cwd", help="Working directory inside Windows (e.g. Z:\\code\\cad-daddy)")
    p_exec.add_argument("command", nargs=argparse.REMAINDER, help="Command to run (prefix with --)")

    p_stop = sub.add_parser("stop", help="Safely stop or suspend the VM (drains admission, checks leases + SolidWorks)")
    p_stop.add_argument("--release-lease", help="Release your own lease ID if no other leases block shutdown")
    p_stop.add_argument("--token", default="", help="Owner token for --release-lease (or set CAD_VM_LEASE_TOKEN)")
    p_stop.add_argument("--suspend", action="store_true", help="Suspend instead of shutting down")
    p_stop.add_argument("--force", action="store_true", help="Stop even if leases or SolidWorks are active/unknown")

    p_st = sub.add_parser("selftest", help="Run solidworks/selftest.py inside the VM (requires active --lease + --token)")
    p_st.add_argument("--lease", help="Active VM lease ID (or set CAD_VM_LEASE); auto-refreshes heartbeat")
    p_st.add_argument("--token", default="", help="Owner token (or set CAD_VM_LEASE_TOKEN)")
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
