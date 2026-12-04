"""Lightweight stdlib HTTP v1 bridge for cad-daddy (`cad serve`).

Binds 127.0.0.1:8443 by default so Tailscale Serve, Cloudflare Tunnel, or SSH tunnels can terminate HTTPS
cleanly while exposing a frontend-agnostic JSON API for remote CLI clients, agents, and TandemCAD.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_PC_DIR = Path(__file__).resolve().parent
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))

from backends import BackendError, EXIT_BUSY, EXIT_ERROR, LocalBackend, ParallelsBackend  # noqa: E402
from config import api_token_from_config, load_config, vm_leases_dir_from_config  # noqa: E402
from jobs import SCHEMA_VERSION  # noqa: E402
import vm  # noqa: E402


def ensure_api_token(cfg: dict[str, Any], explicit_token: str = "") -> tuple[str, Path | None]:
    """Return an API bearer token, generating and saving one (0600) in token_file if none exists."""
    if explicit_token.strip():
        return explicit_token.strip(), None
    existing = api_token_from_config(cfg)
    if existing:
        return existing, None
    tf = Path(cfg["backend"].get("token_file", "~/.cad-daddy/api.token")).expanduser()
    tf.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    tf.write_text(tok + "\n", encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(tf, 0o600)
        except OSError:
            pass
    return tok, tf


def make_server(
    host: str,
    port: int,
    *,
    backend: LocalBackend | ParallelsBackend,
    cfg: dict[str, Any],
    api_token: str,
    cors_origin: str = "",
) -> ThreadingHTTPServer:
    leases_dir = vm_leases_dir_from_config(cfg)

    class CadAPIHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet unless CAD_SERVE_VERBOSE=1
            if os.environ.get("CAD_SERVE_VERBOSE") == "1":
                super().log_message(fmt, *args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = (json.dumps(payload) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if cors_origin:
                self.send_header("Access-Control-Allow-Origin", cors_origin)
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            if not api_token:
                return True
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                self._send_json(401, {"schema_version": SCHEMA_VERSION, "ok": False, "error": "missing bearer token"})
                return False
            provided = auth[7:].strip()
            if not hmac.compare_digest(provided, api_token):
                self._send_json(403, {"schema_version": SCHEMA_VERSION, "ok": False, "error": "invalid bearer token"})
                return False
            return True

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > 1_048_576:
                raise BackendError("Request body too large (>1 MiB)", exit_code=EXIT_ERROR)
            raw = self.rfile.read(length).decode("utf-8")
            obj = json.loads(raw) if raw.strip() else {}
            if not isinstance(obj, dict):
                raise BackendError("JSON body must be an object", exit_code=EXIT_ERROR)
            return obj

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            if cors_origin:
                self.send_header("Access-Control-Allow-Origin", cors_origin)
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if parts == ["v1", "health"]:
                    self._send_json(200, {"schema_version": SCHEMA_VERSION, **backend.health()})
                    return
                if parts == ["v1", "jobs"]:
                    limit = int(qs.get("limit", ["20"])[0])
                    self._send_json(200, {"schema_version": SCHEMA_VERSION, "ok": True, "jobs": backend.list_jobs(limit=limit)})
                    return
                if len(parts) == 3 and parts[:2] == ["v1", "jobs"]:
                    jid = urllib.parse.unquote(parts[2])
                    self._send_json(200, {"schema_version": SCHEMA_VERSION, "ok": True, "job": backend.get_job(jid)})
                    return
                if len(parts) == 4 and parts[:2] == ["v1", "jobs"] and parts[3] == "logs":
                    jid = urllib.parse.unquote(parts[2])
                    stream = qs.get("stream", ["combined"])[0]
                    tail = int(qs.get("tail", ["200"])[0])
                    logs = backend.get_logs(jid, stream=stream, tail=tail)
                    self._send_json(200, {"schema_version": SCHEMA_VERSION, "ok": True, **logs})
                    return
                if parts == ["v1", "leases"]:
                    items = []
                    for l in vm.load_leases(leases_dir):
                        state, reason = vm.lease_status_info(l)
                        safe = {k: v for k, v in l.items() if k != "owner_token"}
                        safe["state"] = state
                        safe["reason"] = reason
                        items.append(safe)
                    self._send_json(
                        200,
                        {
                            "schema_version": SCHEMA_VERSION,
                            "ok": True,
                            "draining": vm.read_drain_state(leases_dir) is not None,
                            "leases": items,
                        },
                    )
                    return
                self._send_json(404, {"schema_version": SCHEMA_VERSION, "ok": False, "error": f"Unknown path {parsed.path}"})
            except BackendError as exc:
                status = 409 if exc.exit_code == EXIT_BUSY else 404 if "not found" in str(exc).lower() else 400
                self._send_json(status, {"schema_version": SCHEMA_VERSION, "ok": False, "error": str(exc), "exit_code": exc.exit_code})
            except Exception as exc:
                self._send_json(500, {"schema_version": SCHEMA_VERSION, "ok": False, "error": str(exc)})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            try:
                body = self._read_json_body()
                if parts == ["v1", "jobs"]:
                    script = str(body.get("script") or "").strip()
                    if not script:
                        raise BackendError("'script' is required", exit_code=EXIT_ERROR)
                    job, created = backend.submit_job(
                        script=script,
                        args=body.get("args") or [],
                        cwd=str(body.get("cwd") or ""),
                        request_id=str(body.get("request_id") or ""),
                        lease_id=str(body.get("lease_id") or ""),
                        owner_token=str(body.get("owner_token") or ""),
                        thread_id=str(body.get("thread_id") or ""),
                        harness=str(body.get("harness") or ""),
                        model=str(body.get("model") or ""),
                        profile=str(body.get("profile") or ""),
                        allow_no_lease=bool(body.get("allow_no_lease", False)),
                    )
                    self._send_json(201 if created else 200, {"schema_version": SCHEMA_VERSION, "ok": True, "created": created, "job": job})
                    return
                if len(parts) == 4 and parts[:2] == ["v1", "jobs"] and parts[3] == "cancel":
                    jid = urllib.parse.unquote(parts[2])
                    res = backend.cancel_job(jid, reason=str(body.get("reason") or "remote cancel"))
                    self._send_json(200, {"schema_version": SCHEMA_VERSION, "ok": True, **res})
                    return
                if parts == ["v1", "leases"]:
                    data = vm.acquire_lease(
                        leases_dir,
                        str(body.get("lease_id") or ""),
                        thread_id=str(body.get("thread_id") or ""),
                        harness=str(body.get("harness") or "remote"),
                        model=str(body.get("model") or ""),
                        profile=str(body.get("profile") or ""),
                        task=str(body.get("task") or ""),
                        ttl_s=float(body.get("ttl_s") or cfg["vm"].get("lease_ttl_s", 900.0)),
                        owner_token=body.get("owner_token") or None,
                    )
                    self._send_json(201, {"schema_version": SCHEMA_VERSION, "ok": True, "lease": data})
                    return
                if len(parts) == 4 and parts[:2] == ["v1", "leases"] and parts[3] == "beat":
                    lid = urllib.parse.unquote(parts[2])
                    data = vm.beat_lease(
                        leases_dir,
                        lid,
                        owner_token=str(body.get("owner_token") or ""),
                        expected_generation=body.get("expected_generation"),
                        task=body.get("task"),
                        ttl_s=body.get("ttl_s"),
                    )
                    self._send_json(200, {"schema_version": SCHEMA_VERSION, "ok": True, "lease": data})
                    return
                self._send_json(404, {"schema_version": SCHEMA_VERSION, "ok": False, "error": f"Unknown path {parsed.path}"})
            except SystemExit as exc:
                self._send_json(409, {"schema_version": SCHEMA_VERSION, "ok": False, "error": str(exc), "exit_code": EXIT_BUSY})
            except BackendError as exc:
                status = 409 if exc.exit_code == EXIT_BUSY else 400
                self._send_json(status, {"schema_version": SCHEMA_VERSION, "ok": False, "error": str(exc), "exit_code": exc.exit_code})
            except Exception as exc:
                self._send_json(500, {"schema_version": SCHEMA_VERSION, "ok": False, "error": str(exc)})

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if len(parts) == 3 and parts[:2] == ["v1", "leases"]:
                    lid = urllib.parse.unquote(parts[2])
                    owner_token = self.headers.get("X-Lease-Token", "") or qs.get("token", [""])[0]
                    force = qs.get("force", ["0"])[0].lower() in ("1", "true", "yes")
                    ok = vm.release_lease(leases_dir, lid, owner_token=owner_token, force=force)
                    self._send_json(200, {"schema_version": SCHEMA_VERSION, "ok": True, "released": ok})
                    return
                self._send_json(404, {"schema_version": SCHEMA_VERSION, "ok": False, "error": f"Unknown path {parsed.path}"})
            except SystemExit as exc:
                self._send_json(409, {"schema_version": SCHEMA_VERSION, "ok": False, "error": str(exc), "exit_code": EXIT_BUSY})
            except Exception as exc:
                self._send_json(500, {"schema_version": SCHEMA_VERSION, "ok": False, "error": str(exc)})

    return ThreadingHTTPServer((host, port), CadAPIHandler)


def serve_forever(
    *,
    host: str,
    port: int,
    backend: LocalBackend | ParallelsBackend,
    cfg: dict[str, Any],
    api_token: str,
    cors_origin: str = "",
) -> int:
    srv = make_server(host, port, backend=backend, cfg=cfg, api_token=api_token, cors_origin=cors_origin)
    print(f"cad serve listening on http://{host}:{port} (backend={backend.name})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\ncad serve stopped.")
    finally:
        srv.server_close()
    return 0
