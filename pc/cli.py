"""Unified, environment-agnostic `cad` CLI for cad-daddy.

Designed for both humans and AI agents across any harness (T3 Code, Claude Code, Codex, Antigravity, OpenCode, Pi),
any CAD kernel adapter (SolidWorks today; FreeCAD/CadQuery/Fusion extensible), and any transport (local Parallels VM,
native Windows workstation, or remote HTTP/Tailscale endpoint).

Run `cad contract` (or `cad contract --json`) for the complete machine-readable interface specification.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_PC_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PC_DIR.parent
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))

from backends import (  # noqa: E402
    BackendError,
    EXIT_BUSY,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_UNAVAILABLE,
    EXIT_USAGE,
    HttpBackend,
    resolve_backend,
)
from config import git_sha, load_config, logs_dir_from_config, vm_leases_dir_from_config  # noqa: E402
from jobs import SCHEMA_VERSION, TERMINAL_STATES  # noqa: E402
import server  # noqa: E402
import tunnel  # noqa: E402
import vm  # noqa: E402

EXIT_CODES = {
    "0": "Success (command or waited job succeeded).",
    "1": "Execution error (script failed, job failed/cancelled, or unexpected error).",
    "2": "Invalid CLI arguments or missing required configuration.",
    "3": "Conflict or busy (missing/mismatched VM lease token, draining VM, active blocker).",
    "4": "Backend unavailable or wait timeout (VM stopped, remote endpoint unreachable, or --timeout-s elapsed).",
}


def build_contract(cfg: dict[str, Any]) -> dict[str, Any]:
    """Complete machine-readable contract for agents, skills, and external connectors."""
    return {
        "schema_version": SCHEMA_VERSION,
        "name": "cad",
        "cad_daddy_sha": git_sha(),
        "exit_codes": EXIT_CODES,
        "global_flags": {
            "--json": "Emit a single versioned JSON object {schema_version, ok, ...} on stdout.",
            "--backend": "auto | parallels | local | http (env CAD_BACKEND).",
            "--endpoint": "Remote cad serve HTTP/HTTPS base URL (env CAD_ENDPOINT).",
            "--api-token": "Bearer token for remote HTTP backend (env CAD_API_TOKEN or ~/.cad-daddy/api.token).",
            "--vm": "Parallels VM name override (env CAD_VM_NAME).",
        },
        "env_vars": {
            "CAD_VM_LEASE": "Active VM lease ID required by parallels backend jobs/exec.",
            "CAD_VM_LEASE_TOKEN": "Opaque owner_token returned by `cad vm lease acquire`.",
            "CAD_BACKEND": "Override backend selection (auto, parallels, local, http).",
            "CAD_ENDPOINT": "Remote `cad serve` URL (e.g. https://<node>.ts.net or http://127.0.0.1:8443).",
            "CAD_API_TOKEN": "Bearer token for `cad serve` / remote HTTP backend.",
            "CAD_LOGS_DIR": "Override canonical append-only logs & job manifest directory.",
            "CAD_VM_LEASES_DIR": "Override shared VM lease registry directory.",
            "CAD_DADDY_CONFIG": "Override TOML config file path.",
        },
        "paths": {
            "logs_dir": str(logs_dir_from_config(cfg)),
            "events_jsonl": str(logs_dir_from_config(cfg) / "events.jsonl"),
            "leases_dir": str(vm_leases_dir_from_config(cfg)),
        },
        "mandatory_rules": [
            "Every agent using a shared CAD VM MUST acquire a tokenized lease (`cad vm lease acquire <id> --thread-id <tid>`) and release it when finished.",
            "Use `cad job submit` + `cad job wait` for CAD/FEA scripts instead of blocking `prlctl exec`; the guest runner keeps the lease alive during long solves and survives harness timeouts.",
            "Pass `--request-id <unique-id>` to `cad job submit` for idempotent retries without spawning duplicate SolidWorks instances.",
            "Never wrap SolidWorks scripts in a bare shell `timeout`; use `cad job cancel <job_id>` if a job must stop.",
            "All STL/STEP exports use mm in model frame (swSTLDontTranslateToPositive); never pin coordinates on a slicer-reoriented 3MF.",
        ],
        "commands": {
            "cad contract [--json]": "Print this interface contract.",
            "cad doctor [--json]": "Inspect backend, VM, RAM budget, SolidWorks, leases, logs, and optional tunnel health.",
            "cad vm <status|start|stop|exec|selftest|lease>": "Manage the local Parallels CAD VM and mandatory tokenized VM leases.",
            "cad job submit --script <path> [--request-id <id>] [--lease <id>] [--token <tok>] [--wait] [-- <args>]": "Submit a detached SolidWorks/Python job (idempotent by request-id).",
            "cad job status <job_id> [--json]": "Read current job manifest, PIDs, heartbeat age, exit code, and stall files.",
            "cad job list [--limit N] [--json]": "List recent jobs newest-first.",
            "cad job logs <job_id> [--stream combined|stdout|stderr] [--tail N] [--json]": "Read job stdout/stderr tail.",
            "cad job wait <job_id> [--poll 2] [--timeout-s 0] [--json]": "Poll until terminal state (succeeded/failed/cancelled); safe to disconnect and reconnect.",
            "cad job cancel <job_id> [--reason ...] [--json]": "Request graceful cancellation of a running detached job.",
            "cad inspect <stl> [sheet.py args...]": "Render 8-view picture sheet, printability check, or mesh diff via solidworks/sheet.py.",
            "cad serve [--host 127.0.0.1] [--port 8443] [--cors-origin <url>]": "Expose the versioned /v1 HTTP JSON API (bearer-token authenticated).",
            "cad tunnel <status|up|down> [--port 8443]": "Optional Tailscale Serve HTTPS helper for `cad serve`.",
        },
        "http_v1_api": {
            "auth": "Authorization: Bearer <CAD_API_TOKEN>",
            "endpoints": [
                "GET  /v1/health",
                "GET  /v1/jobs?limit=20",
                "POST /v1/jobs  {script, args, cwd, request_id, lease_id, owner_token, ...}",
                "GET  /v1/jobs/{job_id}",
                "GET  /v1/jobs/{job_id}/logs?stream=combined&tail=200",
                "POST /v1/jobs/{job_id}/cancel  {reason}",
                "GET  /v1/leases",
                "POST /v1/leases  {lease_id, thread_id, harness, model, profile, task, ttl_s}",
                "POST /v1/leases/{lease_id}/beat  {owner_token, expected_generation, task, ttl_s}",
                "DELETE /v1/leases/{lease_id}  (Header: X-Lease-Token)",
            ],
        },
    }


def _emit(payload: dict[str, Any], *, as_json: bool, text: str = "") -> None:
    if as_json:
        out = {"schema_version": SCHEMA_VERSION, **payload}
        print(json.dumps(out, indent=2))
    elif text:
        print(text)


def _format_job_summary(job: dict[str, Any], *, created: bool | None = None) -> str:
    tag = ""
    if created is True:
        tag = " (new)"
    elif created is False:
        tag = " (idempotent replay)"
    lines = [
        f"Job:      {job.get('job_id')}{tag}",
        f"Status:   {job.get('status')} (backend={job.get('backend')}, sha={job.get('cad_daddy_sha')})",
        f"Script:   {job.get('script')} {' '.join(job.get('args') or [])}".rstrip(),
    ]
    if job.get("cwd"):
        lines.append(f"CWD:      {job['cwd']}")
    if job.get("lease_id"):
        lines.append(f"Lease:    {job['lease_id']} (thread={job.get('thread_id') or '?'})")
    if job.get("duration_s") is not None:
        lines.append(f"Duration: {job['duration_s']}s (exit_code={job.get('exit_code')})")
    elif job.get("heartbeat_age_s") is not None:
        lines.append(f"Beat age: {job['heartbeat_age_s']}s (runner_pid={job.get('runner_pid')}, child_pid={job.get('child_pid')})")
    if job.get("stall_files"):
        lines.append(f"Stalls:   {', '.join(job['stall_files'])}")
    if job.get("error"):
        lines.append(f"Error:    {job['error']}")
    return "\n".join(lines)


def _cmd_contract(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    c = build_contract(cfg)
    if args.json:
        print(json.dumps({"ok": True, **c}, indent=2))
        return EXIT_OK
    lines = [
        f"cad CLI Contract (schema_version={c['schema_version']}, cad-daddy={c['cad_daddy_sha']})",
        "",
        "Exit codes:",
        *[f"  {k}  {v}" for k, v in c["exit_codes"].items()],
        "",
        "Mandatory rules:",
        *[f"  - {r}" for r in c["mandatory_rules"]],
        "",
        "Commands:",
        *[f"  {cmd}\n      {desc}" for cmd, desc in c["commands"].items()],
        "",
        "Environment variables:",
        *[f"  {k:20s} {v}" for k, v in c["env_vars"].items()],
        "",
        "HTTP v1 API (`cad serve`, auth: Authorization: Bearer <CAD_API_TOKEN>):",
        *[f"  {ep}" for ep in c["http_v1_api"]["endpoints"]],
        "",
        "Tip: run `cad contract --json` for machine-readable output.",
    ]
    print("\n".join(lines))
    return EXIT_OK


def _cmd_doctor(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = resolve_backend(
        cfg,
        backend_name=args.backend,
        endpoint=args.endpoint,
        token=args.api_token,
        vm_name=args.vm,
    )
    health = backend.health()
    tun = tunnel.tunnel_status()
    payload = {"ok": bool(health.get("ok", True)), "health": health, "tunnel": tun}
    if args.json:
        _emit(payload, as_json=True)
        return EXIT_OK if payload["ok"] else EXIT_UNAVAILABLE

    lines = [
        f"cad doctor (cad-daddy={health.get('cad_daddy_sha', git_sha())})",
        f"Backend:    {health.get('backend')} ({'OK' if health.get('ok') else 'NOT READY'})",
    ]
    if health.get("remote_endpoint"):
        lines.append(f"Endpoint:   {health['remote_endpoint']}")
    if "vm" in health:
        v = health["vm"]
        lines.append(f"VM:         {v.get('name')} state={v.get('state')} ({v.get('mem_gb')} GiB / {v.get('cpus')} CPUs)")
    if "memory_budget" in health:
        mb = health["memory_budget"]
        lines.append(f"RAM budget: {'OK' if mb.get('ok') else 'TIGHT'} - {mb.get('detail')}")
    if "solidworks" in health:
        sw = health["solidworks"]
        lines.append(f"SolidWorks: {sw.get('state')}" + (f" ({sw.get('detail')})" if sw.get("detail") else ""))
    if "leases" in health:
        lines.append(f"VM leases:  {len(health['leases'])} recorded")
    lines.append(f"Logs dir:   {health.get('logs_dir', logs_dir_from_config(cfg))}")
    lines.append(
        f"Tunnel:     {tun.get('provider')} "
        + (f"running ({tun.get('https_url')})" if tun.get("running") else f"inactive ({tun.get('note', 'not running')})")
    )
    print("\n".join(lines))
    return EXIT_OK if payload["ok"] else EXIT_UNAVAILABLE


def _wait_for_job(backend: Any, job_id: str, *, poll_s: float, timeout_s: float) -> dict[str, Any]:
    deadline = (time.monotonic() + timeout_s) if timeout_s > 0 else None
    while True:
        mf = backend.get_job(job_id)
        if mf.get("status") in TERMINAL_STATES:
            return mf
        if deadline is not None and time.monotonic() >= deadline:
            raise BackendError(
                f"Timed out waiting {timeout_s:.1f}s for job {job_id} (still {mf.get('status')}). "
                f"Job continues running detached; resume with: cad job wait {job_id}",
                exit_code=EXIT_UNAVAILABLE,
            )
        time.sleep(max(0.05, poll_s))


def _cmd_job(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = resolve_backend(
        cfg,
        backend_name=args.backend,
        endpoint=args.endpoint,
        token=args.api_token,
        vm_name=args.vm,
    )
    sub = args.job_cmd
    if sub == "submit":
        script_args = list(args.script_args)
        if script_args and script_args[0] == "--":
            script_args = script_args[1:]
        job, created = backend.submit_job(
            script=args.script,
            args=script_args,
            cwd=args.cwd or "",
            request_id=args.request_id or "",
            lease_id=args.lease or os.environ.get("CAD_VM_LEASE", ""),
            owner_token=args.token or os.environ.get("CAD_VM_LEASE_TOKEN", ""),
            thread_id=args.thread_id or "",
            harness=args.harness or "",
            model=args.model or "",
            profile=args.profile or "",
            allow_no_lease=bool(args.no_lease),
        )
        if args.wait:
            job = _wait_for_job(backend, job["job_id"], poll_s=args.poll, timeout_s=args.timeout_s)
            ok = job.get("status") == "succeeded"
            _emit({"ok": ok, "created": created, "job": job}, as_json=args.json, text=_format_job_summary(job, created=created))
            return EXIT_OK if ok else EXIT_ERROR
        _emit({"ok": True, "created": created, "job": job}, as_json=args.json, text=_format_job_summary(job, created=created))
        return EXIT_OK

    if sub == "status":
        job = backend.get_job(args.job_id)
        _emit({"ok": True, "job": job}, as_json=args.json, text=_format_job_summary(job))
        return EXIT_OK

    if sub == "list":
        items = backend.list_jobs(limit=args.limit)
        if args.json:
            _emit({"ok": True, "jobs": items}, as_json=True)
            return EXIT_OK
        if not items:
            print("(no jobs)")
            return EXIT_OK
        for j in items:
            dur = f"{j['duration_s']}s" if j.get("duration_s") is not None else "running"
            print(f"  {j['job_id']}  {j.get('status', '?'):10s}  {dur:8s}  {j.get('backend', '?'):9s}  {j.get('script', '')}")
        return EXIT_OK

    if sub == "logs":
        logs = backend.get_logs(args.job_id, stream=args.stream, tail=args.tail)
        if args.json:
            _emit({"ok": True, **logs}, as_json=True)
            return EXIT_OK
        if "stdout" in logs and logs["stdout"]:
            print("=== stdout ===")
            print("\n".join(logs["stdout"]))
        if "stderr" in logs and logs["stderr"]:
            print("=== stderr ===")
            print("\n".join(logs["stderr"]))
        if not logs.get("stdout") and not logs.get("stderr"):
            print("(no log output yet)")
        return EXIT_OK

    if sub == "wait":
        job = _wait_for_job(backend, args.job_id, poll_s=args.poll, timeout_s=args.timeout_s)
        ok = job.get("status") == "succeeded"
        _emit({"ok": ok, "job": job}, as_json=args.json, text=_format_job_summary(job))
        return EXIT_OK if ok else EXIT_ERROR

    if sub == "cancel":
        res = backend.cancel_job(args.job_id, reason=args.reason)
        _emit({"ok": True, **res}, as_json=args.json, text=f"cancel {args.job_id}: {res}")
        return EXIT_OK

    return EXIT_USAGE


def _cmd_serve(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = resolve_backend(
        cfg,
        backend_name=args.backend if args.backend != "http" else "auto",
        endpoint="",
        vm_name=args.vm,
    )
    if isinstance(backend, HttpBackend):
        raise BackendError("`cad serve` must wrap a local or parallels backend, not another HTTP endpoint.", exit_code=EXIT_USAGE)
    if args.insecure_no_auth:
        tok, created_file = "", None
    else:
        tok, created_file = server.ensure_api_token(cfg, explicit_token=args.api_token)
        if created_file:
            print(f"Generated bearer token (0600): {created_file}", flush=True)
    host = args.host or str(cfg["backend"].get("serve_host", "127.0.0.1"))
    port = int(args.port or cfg["backend"].get("serve_port", 8443))
    return server.serve_forever(
        host=host,
        port=port,
        backend=backend,
        cfg=cfg,
        api_token=tok,
        cors_origin=args.cors_origin or "",
    )


def _cmd_tunnel(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    port = int(args.port or cfg["backend"].get("serve_port", 8443))
    try:
        if args.tunnel_cmd == "status":
            st = tunnel.tunnel_status()
        elif args.tunnel_cmd == "up":
            st = tunnel.tunnel_up(port=port, mount_path=args.path)
        elif args.tunnel_cmd == "down":
            st = tunnel.tunnel_down()
        else:
            return EXIT_USAGE
    except RuntimeError as exc:
        raise BackendError(str(exc), exit_code=EXIT_UNAVAILABLE) from None

    if args.json:
        _emit({"ok": True, "tunnel": st}, as_json=True)
        return EXIT_OK
    lines = [
        f"Provider: {st.get('provider')} (installed={st.get('installed')}, running={st.get('running')})",
    ]
    if st.get("https_url"):
        lines.append(f"HTTPS:    {st['https_url']}")
    if st.get("tailscale_ips"):
        lines.append(f"IPs:      {', '.join(st['tailscale_ips'])}")
    if st.get("serve_status"):
        lines.append(f"Serve:\n{st['serve_status']}")
    if st.get("note"):
        lines.append(f"Note:     {st['note']}")
    print("\n".join(lines))
    return EXIT_OK


def _make_common_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit versioned JSON envelope on stdout")
    p.add_argument("--backend", default=argparse.SUPPRESS, help="Backend: auto | parallels | local | http (env CAD_BACKEND)")
    p.add_argument("--endpoint", default=argparse.SUPPRESS, help="Remote cad serve URL (env CAD_ENDPOINT)")
    p.add_argument("--api-token", default=argparse.SUPPRESS, help="Bearer token for remote HTTP backend (env CAD_API_TOKEN)")
    p.add_argument("--vm", default=argparse.SUPPRESS, help="Parallels VM name override (env CAD_VM_NAME)")
    return p


def build_parser(cfg: dict[str, Any]) -> argparse.ArgumentParser:
    common = _make_common_parser()
    epilog = (
        "Examples:\n"
        "  cad contract --json                          # Full machine-readable CLI + HTTP API contract\n"
        "  cad doctor --json                            # Check VM, SolidWorks, RAM budget, leases, and tunnel\n"
        "  cad vm lease acquire my-run --thread-id <tid> --harness t3-code --task 'forearm FEA'\n"
        "  cad job submit --script solidworks/selftest.py --request-id st-1 --wait -- model\n"
        "  cad job logs <job_id> --tail 80\n"
        "  cad inspect part.stl --printable +z\n"
        "  cad serve --port 8443                        # Expose bearer-authed /v1 HTTP API locally\n"
        "  cad tunnel up --port 8443                    # Optional Tailscale Serve HTTPS exposure\n"
        "\n"
        "Exit codes: 0=ok, 1=error/failed, 2=usage, 3=conflict/lease-busy, 4=unavailable/timeout."
    )
    parser = argparse.ArgumentParser(
        prog="cad",
        description="Env-agnostic SolidWorks CAD/FEA execution, detached job runner, VM lease authority, and inspection CLI.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--json", action="store_true", default=False, help="Emit versioned JSON envelope on stdout")
    parser.add_argument("--backend", default="", help="Backend: auto | parallels | local | http (env CAD_BACKEND)")
    parser.add_argument("--endpoint", default="", help="Remote cad serve URL (env CAD_ENDPOINT)")
    parser.add_argument("--api-token", default="", help="Bearer token for remote HTTP backend (env CAD_API_TOKEN)")
    parser.add_argument("--vm", default=None, help="Parallels VM name override (env CAD_VM_NAME)")

    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("contract", parents=[common], help="Print complete machine/human interface contract (exit codes, env vars, HTTP v1 API)")
    sub.add_parser("doctor", parents=[common], help="Check backend, VM/SolidWorks state, RAM budget, leases, logs, and tunnel")

    p_job = sub.add_parser(
        "job",
        parents=[common],
        help="Submit, inspect, stream logs from, wait on, or cancel detached CAD/FEA jobs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Detached jobs run inside the CAD VM (or locally/remotely) with automatic lease heartbeats,\n"
            "fast local C:\\Temp scratch, and persistent logs under ~/.cad-daddy/logs/jobs/<job_id>/."
        ),
    )
    jsub = p_job.add_subparsers(dest="job_cmd", required=True)

    p_js = jsub.add_parser("submit", parents=[common], help="Submit a detached Python/SolidWorks script job (idempotent via --request-id)")
    p_js.add_argument("--script", required=True, help="Path to Python script (macOS paths under $HOME auto-map to Z:\\)")
    p_js.add_argument("--cwd", default="", help="Working directory for the script")
    p_js.add_argument("--request-id", default="", help="Idempotency key: re-submitting returns existing job without re-running")
    p_js.add_argument("--lease", default="", help="Active VM lease ID (or set CAD_VM_LEASE)")
    p_js.add_argument("--token", default="", help="Owner token for --lease (or set CAD_VM_LEASE_TOKEN)")
    p_js.add_argument("--no-lease", action="store_true", help="Manual diagnostic override only")
    p_js.add_argument("--thread-id", default="", help="Optional thread/session ID override (defaults from lease)")
    p_js.add_argument("--harness", default="", help="Optional harness override (defaults from lease)")
    p_js.add_argument("--model", default="", help="Optional model override (defaults from lease)")
    p_js.add_argument("--profile", default="", help="Optional VM profile tag")
    p_js.add_argument("--wait", action="store_true", help="Wait until the detached job finishes")
    p_js.add_argument("--poll", type=float, default=2.0, help="Polling interval in seconds when --wait is set")
    p_js.add_argument("--timeout-s", type=float, default=0.0, help="Wait timeout in seconds (0 = wait indefinitely; job keeps running on timeout)")
    p_js.add_argument("script_args", nargs=argparse.REMAINDER, help="Arguments passed to the script (prefix with --)")

    p_jst = jsub.add_parser("status", parents=[common], help="Read job manifest and current state")
    p_jst.add_argument("job_id")

    p_jl = jsub.add_parser("list", parents=[common], help="List recent detached jobs newest-first")
    p_jl.add_argument("--limit", type=int, default=20)

    p_jlog = jsub.add_parser("logs", parents=[common], help="Read stdout/stderr tail for a job")
    p_jlog.add_argument("job_id")
    p_jlog.add_argument("--stream", choices=("combined", "stdout", "stderr"), default="combined")
    p_jlog.add_argument("--tail", type=int, default=200)

    p_jw = jsub.add_parser("wait", parents=[common], help="Poll until a detached job reaches a terminal state")
    p_jw.add_argument("job_id")
    p_jw.add_argument("--poll", type=float, default=2.0)
    p_jw.add_argument("--timeout-s", type=float, default=0.0, help="Seconds to wait (0 = no timeout)")

    p_jc = jsub.add_parser("cancel", parents=[common], help="Request graceful cancellation of a running job")
    p_jc.add_argument("job_id")
    p_jc.add_argument("--reason", default="user requested")

    p_serve = sub.add_parser(
        "serve",
        parents=[common],
        help="Start bearer-authenticated HTTP /v1 bridge for remote CLI/UI/Tailscale frontends",
    )
    p_serve.add_argument("--host", default="", help=f"Bind address (default {cfg['backend'].get('serve_host', '127.0.0.1')})")
    p_serve.add_argument("--port", type=int, default=0, help=f"Bind port (default {cfg['backend'].get('serve_port', 8443)})")
    p_serve.add_argument("--cors-origin", default="", help="Optional Access-Control-Allow-Origin header for browser UIs")
    p_serve.add_argument("--insecure-no-auth", action="store_true", help="Disable bearer auth (local loopback testing only)")

    p_tun = sub.add_parser("tunnel", parents=[common], help="Optional Tailscale Serve HTTPS helper for `cad serve`")
    p_tun.add_argument("--port", type=int, default=0, help="Local `cad serve` port to expose")
    p_tun.add_argument("--path", default="/", help="Optional mount path for `tailscale serve`")
    tsub = p_tun.add_subparsers(dest="tunnel_cmd", required=True)
    tsub.add_parser("status", parents=[common], help="Show Tailscale status, HTTPS DNS name, and serve rules")
    tsub.add_parser("up", parents=[common], help="Expose local `cad serve` over Tailscale HTTPS (`tailscale serve --bg`)")
    tsub.add_parser("down", parents=[common], help="Remove Tailscale Serve forwarding (`tailscale serve reset`)")

    # Pass-through subcommands registered for --help visibility (forwarded before full parse when invoked directly)
    sub.add_parser("vm", help="Manage local Parallels CAD VM and mandatory tokenized leases (delegates to pc/vm.py)")
    sub.add_parser("inspect", help="STL picture sheets, printability, and mesh diff (delegates to solidworks/sheet.py)")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # Clean pass-through for `cad vm ...` and `cad inspect ...` so all their own flags/help work unaltered.
    if raw and raw[0] == "vm":
        return int(vm.main(raw[1:]))
    if raw and raw[0] == "inspect":
        sheet = _REPO_ROOT / "solidworks" / "sheet.py"
        res = subprocess.run([sys.executable, str(sheet), *raw[1:]])
        return int(res.returncode)

    cfg = load_config()
    parser = build_parser(cfg)
    args = parser.parse_args(raw)

    try:
        if args.cmd == "contract":
            return _cmd_contract(cfg, args)
        if args.cmd == "doctor":
            return _cmd_doctor(cfg, args)
        if args.cmd == "job":
            return _cmd_job(cfg, args)
        if args.cmd == "serve":
            return _cmd_serve(cfg, args)
        if args.cmd == "tunnel":
            return _cmd_tunnel(cfg, args)
        return EXIT_USAGE
    except BackendError as exc:
        if getattr(args, "json", False):
            _emit({"ok": False, "error": str(exc), "exit_code": exc.exit_code}, as_json=True)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        if getattr(args, "json", False):
            _emit({"ok": False, "error": str(exc), "exit_code": EXIT_ERROR}, as_json=True)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
