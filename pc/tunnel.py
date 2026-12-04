"""Optional tunnel helper for exposing `cad serve` over Tailscale HTTPS (zero hard dependency).

Works with Tailscale CLI (PATH or macOS Tailscale.app) when present, and never blocks alternative tunnels
such as Cloudflare Tunnel, SSH port forwarding, or a LAN reverse proxy.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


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
    if not exe:
        return {
            "provider": "tailscale",
            "installed": False,
            "running": False,
            "dns_name": "",
            "https_url": "",
            "tailscale_ips": [],
            "serve_status": "",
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
                "note": (st_res.stderr or st_res.stdout or "tailscale not running").strip(),
            }
        data = json.loads(st_res.stdout)
        self_node = data.get("Self") or {}
        dns = str(self_node.get("DNSName") or "").rstrip(".")
        running = str(data.get("BackendState") or "") == "Running"
        serve_res = subprocess.run([exe, "serve", "status"], text=True, capture_output=True, timeout=5)
        serve_txt = (serve_res.stdout or serve_res.stderr or "").strip()
        return {
            "provider": "tailscale",
            "installed": True,
            "running": running,
            "dns_name": dns,
            "https_url": f"https://{dns}" if dns else "",
            "tailscale_ips": list(self_node.get("TailscaleIPs") or []),
            "serve_status": serve_txt,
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
            "note": str(exc),
        }


def tunnel_up(port: int = 8443, *, mount_path: str = "/") -> dict[str, Any]:
    exe = find_tailscale_bin()
    if not exe:
        raise RuntimeError(
            "Tailscale CLI not found. Install Tailscale or expose `cad serve` via another tunnel "
            f"(e.g. `cloudflared tunnel --url http://127.0.0.1:{port}` or `ssh -R`)."
        )
    cmd = [exe, "serve", "--bg"]
    if mount_path and mount_path != "/":
        cmd += ["--set-path", mount_path]
    cmd.append(f"http://127.0.0.1:{port}")
    res = subprocess.run(cmd, text=True, capture_output=True, timeout=15)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or f"tailscale serve failed (rc={res.returncode})").strip())
    st = tunnel_status()
    st["output"] = (res.stdout or "").strip()
    return st


def tunnel_down() -> dict[str, Any]:
    exe = find_tailscale_bin()
    if not exe:
        raise RuntimeError("Tailscale CLI not found.")
    res = subprocess.run([exe, "serve", "reset"], text=True, capture_output=True, timeout=15)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or f"tailscale serve reset failed (rc={res.returncode})").strip())
    st = tunnel_status()
    st["output"] = (res.stdout or "").strip()
    return st
