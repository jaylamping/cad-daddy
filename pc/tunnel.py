"""Optional tunnel helper for exposing `cad serve` over Tailscale HTTPS (zero hard dependency).

Works with Tailscale CLI (PATH or macOS Tailscale.app) when present, records the exact route installed
by cad-daddy in ~/.cad-daddy/tunnel.json so `cad tunnel down` removes only cad-daddy's route rather than
resetting unrelated services on the machine.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def _state_file() -> Path:
    return Path.home() / ".cad-daddy" / "tunnel.json"


def _save_state(data: dict[str, Any]) -> None:
    p = _state_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _load_state() -> dict[str, Any] | None:
    p = _state_file()
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def find_tailscale_bin() -> str | None:
    exe = shutil.which("tailscale")
    if exe:
        return exe
    if sys.platform == "darwin":
        app_bin = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
        if app_bin.is_file():
            return str(app_bin)
    return None


def tunnel_status() -> dict[str, Any]:
    exe = find_tailscale_bin()
    recorded = _load_state()
    if not exe:
        return {
            "provider": "tailscale",
            "installed": False,
            "running": False,
            "dns_name": "",
            "https_url": "",
            "tailscale_ips": [],
            "serve_status": "",
            "managed_route": recorded,
            "note": "Tailscale CLI not found; you can still expose `cad serve` via SSH tunnel or cloudflared.",
        }
    try:
        st_res = subprocess.run([exe, "status", "--json"], text=True, capture_output=True, timeout=5)
        if st_res.returncode != 0:
            return {
                "provider": "tailscale",
                "installed": True,
                "running": False,
                "dns_name": "",
                "https_url": "",
                "tailscale_ips": [],
                "serve_status": "",
                "managed_route": recorded,
                "note": (st_res.stderr or st_res.stdout or "tailscale not running").strip(),
            }
        data = json.loads(st_res.stdout)
        self_node = data.get("Self") or {}
        dns = str(self_node.get("DNSName") or "").rstrip(".")
        running = str(data.get("BackendState") or "") == "Running"
        serve_res = subprocess.run([exe, "serve", "status"], text=True, capture_output=True, timeout=5)
        serve_txt = (serve_res.stdout or serve_res.stderr or "").strip()
        mount = (recorded or {}).get("mount_path", "/")
        https_url = f"https://{dns}{'' if mount == '/' else mount}" if dns else ""
        return {
            "provider": "tailscale",
            "installed": True,
            "running": running,
            "dns_name": dns,
            "https_url": https_url,
            "tailscale_ips": list(self_node.get("TailscaleIPs") or []),
            "serve_status": serve_txt,
            "managed_route": recorded,
        }
    except Exception as exc:
        return {
            "provider": "tailscale",
            "installed": True,
            "running": False,
            "dns_name": "",
            "https_url": "",
            "tailscale_ips": [],
            "serve_status": "",
            "managed_route": recorded,
            "note": str(exc),
        }


def _recorded_routes(state: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not state:
        return []
    if isinstance(state.get("routes"), list):
        return [r for r in state["routes"] if isinstance(r, dict)]
    if state.get("mount_path"):
        return [
            {
                "provider": state.get("provider", "tailscale"),
                "https_port": int(state.get("https_port") or 443),
                "mount_path": str(state.get("mount_path") or "/"),
                "target": str(state.get("target") or ""),
            }
        ]
    return []


def tunnel_up(port: int = 8443, *, mount_path: str = "/cad") -> dict[str, Any]:
    exe = find_tailscale_bin()
    if not exe:
        raise RuntimeError(
            "Tailscale CLI not found. Install Tailscale or expose `cad serve` via another tunnel "
            f"(e.g. `cloudflared tunnel --url http://127.0.0.1:{port}` or `ssh -R`)."
        )
    mount = mount_path if mount_path.startswith("/") else f"/{mount_path}"
    target = f"http://127.0.0.1:{int(port)}"
    cmd = [exe, "serve", "--bg", "--https=443"]
    if mount != "/":
        cmd += ["--set-path", mount]
    cmd.append(target)
    res = subprocess.run(cmd, text=True, capture_output=True, timeout=15)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or f"tailscale serve failed (rc={res.returncode})").strip())
    routes = [r for r in _recorded_routes(_load_state()) if not (r.get("mount_path") == mount and int(r.get("https_port") or 443) == 443)]
    routes.append({"provider": "tailscale", "https_port": 443, "mount_path": mount, "target": target})
    _save_state({"provider": "tailscale", "https_port": 443, "mount_path": mount, "target": target, "routes": routes})
    st = tunnel_status()
    st["output"] = (res.stdout or "").strip()
    return st


def tunnel_down() -> dict[str, Any]:
    exe = find_tailscale_bin()
    if not exe:
        raise RuntimeError("Tailscale CLI not found.")
    routes = _recorded_routes(_load_state())
    if not routes:
        st = tunnel_status()
        st["output"] = "no cad-daddy managed Tailscale Serve route recorded (leaving other routes untouched)"
        return st
    removed: list[str] = []
    remaining: list[dict[str, Any]] = []
    errors: list[str] = []
    for route in routes:
        mount = str(route.get("mount_path") or "/")
        https_port = int(route.get("https_port") or 443)
        cmd = [exe, "serve", f"--https={https_port}"]
        if mount != "/":
            cmd += ["--set-path", mount]
        cmd.append("off")
        res = subprocess.run(cmd, text=True, capture_output=True, timeout=15)
        if res.returncode != 0:
            remaining.append(route)
            errors.append((res.stderr or res.stdout or f"tailscale serve off failed for {mount} (rc={res.returncode})").strip())
        else:
            removed.append(mount)
    if remaining:
        last = remaining[-1]
        _save_state({**last, "routes": remaining})
        raise RuntimeError("; ".join(errors))
    _state_file().unlink(missing_ok=True)
    st = tunnel_status()
    st["output"] = f"removed cad-daddy route(s): {', '.join(removed)}"
    return st
