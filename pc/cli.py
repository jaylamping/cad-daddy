"""Unified, environment-agnostic `cad` CLI for cad-daddy.

Designed for both humans and AI agents across any harness (T3 Code, Claude Code, Codex, Antigravity, OpenCode, Pi),
any CAD kernel adapter (SolidWorks today; FreeCAD/CadQuery/Fusion extensible), and any transport (local Parallels VM,
native Windows workstation, or remote HTTP/Tailscale endpoint).

Run `cad contract` (or `cad contract --json`) for the complete machine-readable interface specification.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import time
from contextlib import redirect_stdout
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
    EXIT_TIMEOUT,
    EXIT_UNAVAILABLE,
    EXIT_USAGE,
    HttpBackend,
    resolve_backend,
)
from config import git_sha, load_config, logs_dir_from_config, vm_leases_dir_from_config  # noqa: E402
from jobs import SCHEMA_VERSION, TERMINAL_STATES  # noqa: E402
import daily_audit  # noqa: E402
import friction  # noqa: E402
import reviews  # noqa: E402
import server  # noqa: E402
import tunnel  # noqa: E402
import vm  # noqa: E402

CONTRACT_VERSION = "1.2"
EXIT_FINDINGS = 6

EXIT_CODES = {
    "0": "Success (command or waited job succeeded; or `cad friction`/`cad audit` found no actionable issues).",
    "1": "Execution error (script failed, job failed/cancelled/lost, or unexpected error).",
    "2": "Invalid CLI arguments, disallowed script path, or missing required configuration.",
    "3": "Conflict or busy (missing/mismatched VM lease token, draining VM, request_id payload mismatch, active blocker).",
    "4": "Backend unavailable (VM stopped, prlctl missing, or remote endpoint unreachable).",
    "5": "Wait timeout elapsed (detached job continues running; resume with `cad job wait <job_id>`).",
    "6": "Actionable friction/audit findings detected (returned only when `--fail-on-findings` is passed).",
}


def build_contract(cfg: dict[str, Any]) -> dict[str, Any]:
    """Complete machine-readable contract for agents, skills, and external connectors."""
    return {
        "contract_version": CONTRACT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "name": "cad",
        "cad_daddy_sha": git_sha(),
        "exit_codes": EXIT_CODES,
        "job_statuses": ["queued", "running", "succeeded", "failed", "cancelled", "lost"],
        "global_flags": {
            "--json": "Emit a single versioned JSON object {schema_version, ok, ...} on stdout.",
            "--backend": "auto | parallels | local | http (env CAD_BACKEND).",
            "--endpoint": "Remote cad serve HTTP/HTTPS base URL (env CAD_ENDPOINT).",
            "--api-token": "Bearer token for remote HTTP backend (env CAD_API_TOKEN or ~/.cad-daddy/api.token).",
            "--vm": "Parallels VM name override (env CAD_VM_NAME).",
        },
        "env_vars": {
            "CAD_VM_LEASE": "Active VM lease ID required by parallels/remote job submission and vm exec.",
            "CAD_VM_LEASE_TOKEN": "Opaque owner_token returned by `cad vm lease acquire`.",
            "CAD_BACKEND": "Override backend selection (auto, parallels, local, http).",
            "CAD_ENDPOINT": "Remote `cad serve` URL (e.g. https://<node>.ts.net/cad or http://127.0.0.1:8443).",
            "CAD_API_TOKEN": "Bearer token for `cad serve` / remote HTTP backend.",
            "CAD_LOGS_DIR": "Override canonical append-only logs & job manifest directory.",
            "CAD_SCRATCH_DIR": "Override fast local scratch directory for detached jobs.",
            "CAD_VM_LEASES_DIR": "Override shared VM lease registry directory.",
            "CAD_GUEST_REPO_SHARE": "Override Windows guest repo share path (auto-mapped from $HOME if unset).",
            "CAD_ALLOWED_SCRIPT_ROOTS": "Path-separated allowlist of root directories for submitted scripts.",
            "CAD_DADDY_CONFIG": "Override TOML config file path.",
        },
        "injected_job_env_vars": [
            "CAD_DADDY_ROOT",
            "CAD_JOB_ID",
            "CAD_JOB_DIR",
            "CAD_LOGS_DIR",
            "CAD_SCRATCH_DIR",
            "CAD_CANCEL_FILE",
            "PYTHONUNBUFFERED",
        ],
        "paths": {
            "logs_dir": str(logs_dir_from_config(cfg)),
            "events_jsonl": str(logs_dir_from_config(cfg) / "events.jsonl"),
            "leases_dir": str(vm_leases_dir_from_config(cfg)),
        },
        "security_boundaries": [
            "Submitted scripts must end in .py, must never start with '-' (blocks -c/-m), and must resolve inside allowed_script_roots.",
            "POST /v1/jobs always enforces server-side lease ownership (remote allow_no_lease is ignored); DELETE /v1/leases/{id} requires X-Lease-Token header (no query-string tokens or remote force-release).",
            "Durable lease files store only owner_token_sha256; owner_token is returned once on acquire.",
            "`cad serve --insecure-no-auth` is refused on non-loopback bind hosts.",
        ],
        "mandatory_rules": [
            "Every agent using a shared CAD VM MUST acquire a tokenized lease (`cad vm lease acquire <id> --thread-id <tid>`) and release it when finished.",
            "Use `cad job submit` + `cad job wait` for CAD/FEA scripts instead of blocking `prlctl exec`; the guest runner keeps the lease alive during long solves and survives harness timeouts.",
            "Pass `--request-id <unique-id>` to `cad job submit` for idempotent retries; reusing a request_id with a different owner or payload fails with exit 3 / HTTP 409.",
            "Never wrap SolidWorks scripts in a bare shell `timeout`; use `cad job cancel <job_id>` (cooperative CAD_CANCEL_FILE + process-group signal).",
        ],
        "commands": {
            "cad contract [--json]": "Print this interface contract.",
            "cad doctor [--json]": "Inspect backend, capabilities, VM, RAM budget, SolidWorks, leases, logs, and optional tunnel health.",
            "cad vm <status|start|stop|exec|selftest|lease>": "Manage the local Parallels CAD VM and tokenized leases (lease subcommands route over HTTP when CAD_ENDPOINT is set).",
            "cad job submit --script <path.py> [--request-id <id>] [--lease <id>] [--token <tok>] [--wait] [-- <args>]": "Submit a detached Python/CAD script job (idempotent by request-id).",
            "cad job status <job_id> [--json]": "Read current job manifest, PIDs, heartbeat age, lost-runner reconciliation, exit code, and stall files.",
            "cad job list [--limit N] [--json]": "List recent jobs newest-first.",
            "cad job logs <job_id> [--stream combined|stdout|stderr] [--tail N] [--json]": "Read bounded stdout/stderr tail (up to 256 KiB per stream).",
            "cad job wait <job_id> [--poll 2] [--timeout-s 0] [--json]": "Poll until terminal state (succeeded/failed/cancelled/lost); exits 5 on timeout.",
            "cad job cancel <job_id> [--reason ...] [--json]": "Request cooperative cancellation of a running or queued detached job.",
            "cad inspect <stl> [sheet.py args...]": "Render 8-view picture sheet, printability check, or mesh diff via solidworks/sheet.py.",
            "cad review <list|show|claim|reply|propose|suggest> [--workspace .] [--json]": "Read and reply to TandemCAD Schema 2 3D review pins in .tandemcad/reviews/ (human-only fixed/wontfix enforced).",
            "cad friction [--since-hours 24] [--runs-root DIR] [--fail-on-findings] [--json]": "Read-only telemetry summary of failures, lost jobs, stalls, duration regressions, and lease issues (zero VM wakeups).",
            "cad audit [--since-hours 24] [--watermark-file FILE] [--dry-run] [--write-brief FILE] [--fail-on-findings] [--json]": "Watermark-fenced incremental log audit emitting a sanitized markdown brief for impartial draft PRs (zero VM wakeups).",
            "cad serve [--host 127.0.0.1] [--port 8443] [--cors-origin <url>]": "Expose the versioned /v1 HTTP JSON API (bearer-token authenticated).",
            "cad tunnel <status|up|down> [--port 8443] [--path /cad]": "Optional Tailscale Serve HTTPS helper for `cad serve` (removes only its own route on `down`).",
        },
        "vm_subcommands": [
            "cad vm status",
            "cad vm start --profile <slice|model|fea|heavy> --lease <id> --thread-id <tid>",
            "cad vm stop [--release-lease <id> --token <tok>] [--suspend]",
            "cad vm exec --lease <id> --token <tok> [--cwd <dir>] -- <cmd...>",
            "cad vm selftest --lease <id> --token <tok> [tests...]",
            "cad vm lease <acquire|beat|release|list|prune>",
        ],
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


def _classify_vm_exit(msg: str) -> int:
    low = msg.lower()
    if any(k in low for k in ("lease", "token", "draining", "refusing to stop", "refusing to overwrite", "refusing to revive", "already running")):
        return EXIT_BUSY
    if any(k in low for k in ("prlctl not found", "could not inspect", "timed out")):
        return EXIT_UNAVAILABLE
    return EXIT_ERROR


def _cmd_contract(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    c = build_contract(cfg)
    if args.json:
        print(json.dumps({"ok": True, **c}, indent=2))
        return EXIT_OK
    lines = [
        f"cad CLI Contract (contract={c['contract_version']}, schema_version={c['schema_version']}, cad-daddy={c['cad_daddy_sha']})",
        "",
        "Exit codes:",
        *[f"  {k}  {v}" for k, v in c["exit_codes"].items()],
        "",
        "Job statuses: " + ", ".join(c["job_statuses"]),
        "",
        "Mandatory rules:",
        *[f"  - {r}" for r in c["mandatory_rules"]],
        "",
        "Commands:",
        *[f"  {cmd}\n      {desc}" for cmd, desc in c["commands"].items()],
        "",
        "Environment variables:",
        *[f"  {k:24s} {v}" for k, v in c["env_vars"].items()],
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
    if "capabilities" in health:
        caps = health["capabilities"]
        lines.append(f"Kernels:    {', '.join(caps.get('kernels') or [])} (solidworks_ready={caps.get('can_run_solidworks')})")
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
                exit_code=EXIT_TIMEOUT,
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
            require_lease=not bool(args.no_lease) if backend.name != "local" else False,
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
            dur = f"{j['duration_s']}s" if j.get("duration_s") is not None else j.get("status", "?")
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


def _cmd_review(args: argparse.Namespace) -> int:
    ws = Path(args.workspace).expanduser()
    sub = args.review_cmd
    try:
        if sub == "list":
            res = reviews.list_reviews(ws, status_filter=args.status)
            if args.json:
                _emit({"ok": True, **res}, as_json=True)
                return EXIT_OK
            if not res["models"]:
                print(f"(no TandemCAD reviews in {res['workspace']}/.tandemcad/reviews)")
                return EXIT_OK
            for m in res["models"]:
                print(f"{m['file']}  (v{m['version']}, {len(m['matching_comments'])}/{m['total_comments']} matching)")
                for c in m["matching_comments"]:
                    p = c.get("anchor", {}).get("p", [0, 0, 0])
                    stale = " [STALE]" if c.get("stale") else ""
                    print(f"  [{c.get('status')}/{c.get('severity')}] {c.get('id')} on {c.get('part')} @ ({p[0]}, {p[1]}, {p[2]}) mm{stale}: {c.get('text')}")
                    if c.get("fix"):
                        print(f"      fix: {c['fix']}")
            return EXIT_OK

        if sub == "show":
            res = reviews.show_review(ws, args.model_path)
            if args.json:
                _emit({"ok": True, **res}, as_json=True)
                return EXIT_OK
            print(f"{res['file']} (v{res['version']}, current_sha={(res['current_sha'] or 'missing')[:12]})")
            for c in res["comments"]:
                p = c.get("anchor", {}).get("p", [0, 0, 0])
                n = c.get("anchor", {}).get("n", [0, 0, 1])
                stale = " [STALE]" if c.get("stale") else ""
                print(f"  [{c.get('status')}/{c.get('severity')}] {c.get('id')} part={c.get('part')} p={p} n={n}{stale}")
                print(f"      text: {c.get('text')}")
                if c.get("fix"):
                    print(f"      fix:  {c['fix']}")
            return EXIT_OK

        if sub == "claim":
            res = reviews.claim_comment(ws, args.model_path, args.comment_id, by=args.by)
            _emit({"ok": True, **res}, as_json=args.json, text=f"claimed {args.comment_id} on {res['file']} (v{res['version']})")
            return EXIT_OK

        if sub == "reply":
            res = reviews.reply_comment(ws, args.model_path, args.comment_id, by=args.by, text=args.text)
            _emit({"ok": True, **res}, as_json=args.json, text=f"replied to {args.comment_id} on {res['file']} (v{res['version']})")
            return EXIT_OK

        if sub == "propose":
            res = reviews.propose_fix(ws, args.model_path, args.comment_id, by=args.by, note=args.note)
            _emit({"ok": True, **res}, as_json=args.json, text=f"proposed fix for {args.comment_id} on {res['file']} (rev={res['rev'][:12]}, v{res['version']})")
            return EXIT_OK

        if sub == "suggest":
            res = reviews.suggest_comment(
                ws,
                args.model_path,
                part=args.part,
                p=args.p,
                n=args.n,
                severity=args.severity,
                text=args.text,
                fix=args.fix,
                agent=args.agent,
                model_name=args.model_name,
            )
            _emit({"ok": True, **res}, as_json=args.json, text=f"suggested {res['comment']['id']} on {res['file']} (v{res['version']})")
            return EXIT_OK
        return EXIT_USAGE
    except reviews.ReviewConflictError as exc:
        raise BackendError(str(exc), exit_code=EXIT_BUSY) from None
    except FileNotFoundError as exc:
        raise BackendError(str(exc), exit_code=EXIT_ERROR) from None
    except TimeoutError as exc:
        raise BackendError(str(exc), exit_code=EXIT_BUSY) from None
    except ValueError as exc:
        raise BackendError(str(exc), exit_code=EXIT_USAGE) from None


def _cmd_serve(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = resolve_backend(
        cfg,
        backend_name=args.backend if args.backend != "http" else "auto",
        endpoint="",
        vm_name=args.vm,
    )
    if isinstance(backend, HttpBackend):
        raise BackendError("`cad serve` must wrap a local or parallels backend, not another HTTP endpoint.", exit_code=EXIT_USAGE)
    host = args.host or str(cfg["backend"].get("serve_host", "127.0.0.1"))
    port = int(args.port or cfg["backend"].get("serve_port", 8443))
    if args.insecure_no_auth:
        if host not in server.LOOPBACK_HOSTS:
            raise BackendError(
                f"Refusing --insecure-no-auth on non-loopback host {host!r}; bind 127.0.0.1 or enable bearer auth.",
                exit_code=EXIT_USAGE,
            )
        tok, created_file = "", None
    else:
        tok, created_file = server.ensure_api_token(cfg, explicit_token=args.api_token)
        if created_file:
            print(f"Generated bearer token (0600): {created_file}", flush=True)
    return server.serve_forever(
        host=host,
        port=port,
        backend=backend,
        cfg=cfg,
        api_token=tok,
        cors_origin=args.cors_origin or "",
    )


def _cmd_tunnel(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    port = int(getattr(args, "port", 0) or cfg["backend"].get("serve_port", 8443))
    mount = getattr(args, "path", "/cad") or "/cad"
    try:
        if args.tunnel_cmd == "status":
            st = tunnel.tunnel_status()
        elif args.tunnel_cmd == "up":
            st = tunnel.tunnel_up(port=port, mount_path=mount)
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
    if st.get("output"):
        lines.append(f"Result:   {st['output']}")
    if st.get("note"):
        lines.append(f"Note:     {st['note']}")
    print("\n".join(lines))
    return EXIT_OK


def _dispatch_remote_vm_lease(be: HttpBackend, rest: list[str], *, as_json: bool) -> int:
    """Route `cad vm lease ...` to the remote HTTP authority when CAD_ENDPOINT / --endpoint is configured."""
    p = argparse.ArgumentParser(prog="cad vm lease")
    sub = p.add_subparsers(dest="lease_cmd", required=True)
    sub.add_parser("list")
    pa = sub.add_parser("acquire")
    pa.add_argument("lease_id")
    pa.add_argument("--thread-id", required=True)
    pa.add_argument("--harness", default="remote")
    pa.add_argument("--model", default="")
    pa.add_argument("--profile", default="")
    pa.add_argument("--task", default="")
    pa.add_argument("--ttl-s", type=float, default=None)
    pa.add_argument("--token", default="")
    pb = sub.add_parser("beat")
    pb.add_argument("lease_id")
    pb.add_argument("--token", default="")
    pb.add_argument("--generation", type=int, default=None)
    pb.add_argument("--task", default=None)
    pb.add_argument("--ttl-s", type=float, default=None)
    pr = sub.add_parser("release")
    pr.add_argument("lease_id")
    pr.add_argument("--token", default="")
    args = p.parse_args(rest)

    if args.lease_cmd == "list":
        res = be.list_leases()
        if as_json:
            _emit({"ok": True, **res}, as_json=True)
        else:
            for l in res.get("leases", []):
                print(vm.format_lease_line(l, l.get("state", "?"), l.get("reason", "")))
        return EXIT_OK
    if args.lease_cmd == "acquire":
        data = be.acquire_lease(
            lease_id=args.lease_id,
            thread_id=args.thread_id,
            harness=args.harness,
            model=args.model,
            profile=args.profile,
            task=args.task,
            ttl_s=args.ttl_s,
            owner_token=args.token or os.environ.get("CAD_VM_LEASE_TOKEN") or None,
        )
        _emit({"ok": True, "lease": data}, as_json=True if as_json else True)
        return EXIT_OK
    if args.lease_cmd == "beat":
        tok = args.token or os.environ.get("CAD_VM_LEASE_TOKEN", "")
        data = be.beat_lease(
            args.lease_id,
            owner_token=tok,
            expected_generation=args.generation,
            task=args.task,
            ttl_s=args.ttl_s,
        )
        _emit({"ok": True, "lease": data}, as_json=as_json, text=f"refreshed {data['lease_id']} (gen={data['generation']})")
        return EXIT_OK
    if args.lease_cmd == "release":
        tok = args.token or os.environ.get("CAD_VM_LEASE_TOKEN", "")
        res = be.release_lease(args.lease_id, owner_token=tok)
        _emit({"ok": True, **res}, as_json=as_json, text=f"released {args.lease_id}")
        return EXIT_OK
    return EXIT_USAGE


def _cmd_friction(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    logs_dir = Path(args.logs_dir).expanduser() if args.logs_dir else logs_dir_from_config(cfg)
    leases_dir = Path(args.leases_dir).expanduser() if args.leases_dir else vm_leases_dir_from_config(cfg)
    runs_roots = [Path(r).expanduser() for r in (args.runs_root or [])]
    try:
        since_hours = friction.validate_since_hours(args.since_hours)
        report = friction.analyze_friction(
            logs_dir=logs_dir,
            leases_dir=leases_dir,
            runs_roots=runs_roots or None,
            since_hours=since_hours,
        )
        report.pop("_next_state", None)
    except ValueError as exc:
        if as_json:
            _emit({"ok": False, "error": str(exc), "exit_code": EXIT_USAGE}, as_json=True)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except OSError as exc:
        if as_json:
            _emit({"ok": False, "error": str(exc), "exit_code": EXIT_ERROR}, as_json=True)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    _emit(report, as_json=as_json, text=friction.format_friction_text(report))
    if args.fail_on_findings and report.get("actionable"):
        return EXIT_FINDINGS
    return EXIT_OK


def _cmd_audit(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    logs_dir = Path(args.logs_dir).expanduser() if args.logs_dir else logs_dir_from_config(cfg)
    leases_dir = Path(args.leases_dir).expanduser() if args.leases_dir else vm_leases_dir_from_config(cfg)
    wm_path = Path(args.watermark_file).expanduser() if args.watermark_file else None
    runs_roots = [Path(r).expanduser() for r in (args.runs_root or [])]
    brief_path = Path(args.write_brief).expanduser() if args.write_brief else None
    try:
        since_hours = friction.validate_since_hours(args.since_hours)
        result = daily_audit.run_daily_audit(
            logs_dir=logs_dir,
            leases_dir=leases_dir,
            runs_roots=runs_roots or None,
            watermark_file=wm_path,
            write_brief_path=brief_path,
            since_hours=since_hours,
            dry_run=bool(args.dry_run),
        )
    except ValueError as exc:
        if as_json:
            _emit({"ok": False, "error": str(exc), "exit_code": EXIT_USAGE}, as_json=True)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except (OSError, TimeoutError) as exc:
        code = EXIT_BUSY if isinstance(exc, TimeoutError) else EXIT_ERROR
        if as_json:
            _emit({"ok": False, "error": str(exc), "exit_code": code}, as_json=True)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return code

    if as_json:
        _emit(result, as_json=True)
    elif result.get("actionable"):
        print(result["brief_markdown"], end="")
    elif not result.get("new_activity"):
        print(f"cad audit: quiet (no new logs since {result['window']['since_iso']})")
    else:
        print(friction.format_friction_text(result))

    if args.fail_on_findings and result.get("actionable"):
        return EXIT_FINDINGS
    return EXIT_OK


def _extract_leading_globals(raw: list[str]) -> tuple[dict[str, Any], list[str]]:
    """Peel leading global flags (--json, --backend, --endpoint, --api-token, --vm) before subcommand dispatch."""
    g: dict[str, Any] = {"json": False, "backend": "", "endpoint": "", "api_token": "", "vm": None}
    i = 0
    while i < len(raw):
        arg = raw[i]
        if arg == "--json":
            g["json"] = True
            i += 1
        elif arg in ("--backend", "--endpoint", "--api-token", "--vm") and i + 1 < len(raw):
            key = arg[2:].replace("-", "_")
            g[key] = raw[i + 1]
            i += 2
        elif arg.startswith(("--backend=", "--endpoint=", "--api-token=", "--vm=")):
            k, v = arg.split("=", 1)
            g[k[2:].replace("-", "_")] = v
            i += 1
        else:
            break
    return g, raw[i:]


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
        "  cad doctor --json                            # Check backend, capabilities, VM, leases, and tunnel\n"
        "  cad vm lease acquire my-run --thread-id <tid> --harness t3-code --task 'forearm FEA'\n"
        "  cad job submit --script solidworks/selftest.py --request-id st-1 --wait -- model\n"
        "  cad job logs <job_id> --tail 80\n"
        "  cad inspect part.stl --printable +z\n"
        "  cad serve --port 8443                        # Expose bearer-authed /v1 HTTP API locally\n"
        "  cad tunnel up --port 8443 --path /cad        # Optional Tailscale Serve HTTPS exposure\n"
        "\n"
        "Exit codes: 0=ok, 1=error/failed, 2=usage, 3=conflict/lease-busy, 4=unavailable, 5=timeout."
    )
    parser = argparse.ArgumentParser(
        prog="cad",
        description="Env-agnostic CAD/FEA execution, detached job runner, VM lease authority, and inspection CLI.",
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
    sub.add_parser("doctor", parents=[common], help="Check backend, capabilities, VM/SolidWorks state, RAM budget, leases, logs, and tunnel")

    p_job = sub.add_parser(
        "job",
        parents=[common],
        help="Submit, inspect, stream logs from, wait on, or cancel detached CAD/FEA jobs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Detached jobs run inside the CAD VM (or locally/remotely) with automatic lease heartbeats,\n"
            "fast local scratch, and persistent logs under ~/.cad-daddy/logs/jobs/<job_id>/."
        ),
    )
    jsub = p_job.add_subparsers(dest="job_cmd", required=True)

    p_js = jsub.add_parser("submit", parents=[common], help="Submit a detached Python/CAD script job (idempotent via --request-id)")
    p_js.add_argument("--script", required=True, help="Path to .py script (macOS paths under $HOME auto-map to VM share drive)")
    p_js.add_argument("--cwd", default="", help="Working directory for the script")
    p_js.add_argument("--request-id", default="", help="Idempotency key: re-submitting with matching payload returns existing job")
    p_js.add_argument("--lease", default="", help="Active VM lease ID (or set CAD_VM_LEASE)")
    p_js.add_argument("--token", default="", help="Owner token for --lease (or set CAD_VM_LEASE_TOKEN)")
    p_js.add_argument("--no-lease", action="store_true", help="Manual local diagnostic override only (ignored by remote server)")
    p_js.add_argument("--thread-id", default="", help="Optional thread/session ID override (defaults from lease)")
    p_js.add_argument("--harness", default="", help="Optional harness override (defaults from lease)")
    p_js.add_argument("--model", default="", help="Optional model override (defaults from lease)")
    p_js.add_argument("--profile", default="", help="Optional VM profile tag")
    p_js.add_argument("--wait", action="store_true", help="Wait until the detached job finishes")
    p_js.add_argument("--poll", type=float, default=2.0, help="Polling interval in seconds when --wait is set")
    p_js.add_argument("--timeout-s", type=float, default=0.0, help="Wait timeout in seconds (0 = indefinitely; exits 5 on timeout)")
    p_js.add_argument("script_args", nargs=argparse.REMAINDER, help="Arguments passed to the script (prefix with --)")

    p_jst = jsub.add_parser("status", parents=[common], help="Read job manifest and current state")
    p_jst.add_argument("job_id")

    p_jl = jsub.add_parser("list", parents=[common], help="List recent detached jobs newest-first")
    p_jl.add_argument("--limit", type=int, default=20)

    p_jlog = jsub.add_parser("logs", parents=[common], help="Read bounded stdout/stderr tail for a job")
    p_jlog.add_argument("job_id")
    p_jlog.add_argument("--stream", choices=("combined", "stdout", "stderr"), default="combined")
    p_jlog.add_argument("--tail", type=int, default=200)

    p_jw = jsub.add_parser("wait", parents=[common], help="Poll until a detached job reaches a terminal state")
    p_jw.add_argument("job_id")
    p_jw.add_argument("--poll", type=float, default=2.0)
    p_jw.add_argument("--timeout-s", type=float, default=0.0, help="Seconds to wait (0 = no timeout; exits 5 on timeout)")

    p_jc = jsub.add_parser("cancel", parents=[common], help="Request cooperative cancellation of a running or queued job")
    p_jc.add_argument("job_id")
    p_jc.add_argument("--reason", default="user requested")

    p_rev = sub.add_parser(
        "review",
        parents=[common],
        help="Read, claim, reply to, or propose fixes for TandemCAD 3D review pins (.tandemcad/reviews/)",
    )
    rsub = p_rev.add_subparsers(dest="review_cmd", required=True)
    p_rl = rsub.add_parser("list", parents=[common], help="List TandemCAD review pins across a workspace")
    p_rl.add_argument("--workspace", default=".", help="Workspace root containing .tandemcad/reviews/")
    p_rl.add_argument("--status", default="open", help="Filter by status: open | claimed | proposed | suggested | fixed | wontfix | all")

    p_rs = rsub.add_parser("show", parents=[common], help="Show all pins for one model path")
    p_rs.add_argument("model_path", help="Workspace-relative path to the reviewed STL/STEP/3MF/GLB")
    p_rs.add_argument("--workspace", default=".", help="Workspace root")

    p_rc = rsub.add_parser("claim", parents=[common], help="Mark an open pin as claimed by an agent")
    p_rc.add_argument("model_path")
    p_rc.add_argument("comment_id")
    p_rc.add_argument("--by", required=True, help="Agent or session identifier claiming the pin")
    p_rc.add_argument("--workspace", default=".")

    p_rr = rsub.add_parser("reply", parents=[common], help="Append a reply to a pin's thread")
    p_rr.add_argument("model_path")
    p_rr.add_argument("comment_id")
    p_rr.add_argument("--by", required=True)
    p_rr.add_argument("--text", required=True)
    p_rr.add_argument("--workspace", default=".")

    p_rp = rsub.add_parser("propose", parents=[common], help="Mark a pin proposed and stamp the re-exported model's current SHA-256")
    p_rp.add_argument("model_path")
    p_rp.add_argument("comment_id")
    p_rp.add_argument("--by", required=True)
    p_rp.add_argument("--note", default="", help="Brief description of the fix")
    p_rp.add_argument("--workspace", default=".")

    p_rg = rsub.add_parser("suggest", parents=[common], help="Add a new agent-suggested pin in part-local mm")
    p_rg.add_argument("model_path")
    p_rg.add_argument("--part", required=True, help="Part/node path inside the model")
    p_rg.add_argument("--p", required=True, help="Anchor point x,y,z in part-local mm")
    p_rg.add_argument("--n", default="0,0,1", help="Part-local surface normal nx,ny,nz")
    p_rg.add_argument("--severity", choices=reviews.SEVERITIES, default="major")
    p_rg.add_argument("--text", required=True)
    p_rg.add_argument("--fix", default="")
    p_rg.add_argument("--agent", required=True, help="Agent name")
    p_rg.add_argument("--model-name", default="", help="Optional LLM model identifier")
    p_rg.add_argument("--workspace", default=".")

    p_serve = sub.add_parser(
        "serve",
        parents=[common],
        help="Start bearer-authenticated HTTP /v1 bridge for remote CLI/UI/Tailscale frontends",
    )
    p_serve.add_argument("--host", default="", help=f"Bind address (default {cfg['backend'].get('serve_host', '127.0.0.1')})")
    p_serve.add_argument("--port", type=int, default=0, help=f"Bind port (default {cfg['backend'].get('serve_port', 8443)})")
    p_serve.add_argument("--cors-origin", default="", help="Optional Access-Control-Allow-Origin header for browser UIs")
    p_serve.add_argument("--insecure-no-auth", action="store_true", help="Disable bearer auth (loopback bind hosts only)")

    p_tun = sub.add_parser("tunnel", parents=[common], help="Optional Tailscale Serve HTTPS helper for `cad serve`")
    p_tun.add_argument("--port", type=int, default=0, help="Local `cad serve` port to expose")
    p_tun.add_argument("--path", default="/cad", help="Mount path for `tailscale serve` (default /cad)")
    tsub = p_tun.add_subparsers(dest="tunnel_cmd", required=True)
    tsub.add_parser("status", parents=[common], help="Show Tailscale status, HTTPS DNS name, and serve rules")
    p_tup = tsub.add_parser("up", parents=[common], help="Expose local `cad serve` over Tailscale HTTPS (`tailscale serve --bg`)")
    p_tup.add_argument("--port", type=int, default=argparse.SUPPRESS, help="Local `cad serve` port to expose")
    p_tup.add_argument("--path", default=argparse.SUPPRESS, help="Mount path for `tailscale serve` (default /cad)")
    tsub.add_parser("down", parents=[common], help="Remove ONLY cad-daddy's recorded Tailscale Serve route")

    p_fric = sub.add_parser(
        "friction",
        parents=[common],
        help="Read-only friction & regression summary over host logs (zero VM wakeups)",
    )
    p_fric.add_argument("--since-hours", type=float, default=friction.DEFAULT_SINCE_HOURS, help="Lookback window in hours (default 24)")
    p_fric.add_argument("--logs-dir", default="", help="Override logs directory (default from config)")
    p_fric.add_argument("--leases-dir", default="", help="Override VM leases directory (default from config)")
    p_fric.add_argument("--runs-root", action="append", default=[], help="Optional root folder(s) to scan for runs.log")
    p_fric.add_argument("--fail-on-findings", action="store_true", help="Exit 6 when actionable findings exist")

    p_aud = sub.add_parser(
        "audit",
        parents=[common],
        help="Watermark-fenced incremental daily log audit (zero VM wakeups)",
    )
    p_aud.add_argument("--since-hours", type=float, default=friction.DEFAULT_SINCE_HOURS, help="Initial lookback window on first run (default 24)")
    p_aud.add_argument("--logs-dir", default="", help="Override logs directory (default from config)")
    p_aud.add_argument("--leases-dir", default="", help="Override VM leases directory (default from config)")
    p_aud.add_argument("--watermark-file", default="", help="Override watermark state JSON path")
    p_aud.add_argument("--runs-root", action="append", default=[], help="Optional root folder(s) to scan for runs.log")
    p_aud.add_argument("--dry-run", action="store_true", help="Audit without advancing the watermark")
    p_aud.add_argument("--write-brief", default="", help="Write markdown audit brief to path BEFORE advancing watermark when actionable")
    p_aud.add_argument("--fail-on-findings", action="store_true", help="Exit 6 when actionable findings exist")

    sub.add_parser("vm", help="Manage local Parallels CAD VM and mandatory tokenized leases (delegates to pc/vm.py)")
    sub.add_parser("inspect", help="STL picture sheets, printability, and mesh diff (delegates to solidworks/sheet.py)")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    cfg = load_config()
    g, rest = _extract_leading_globals(raw)

    if rest and rest[0] == "vm":
        vm_args = rest[1:]
        if g["vm"] and "--vm" not in vm_args:
            vm_args = ["--vm", g["vm"], *vm_args]
        try:
            # If pointing at a remote HTTP endpoint, route `cad vm lease ...` to the remote authority!
            ep = (g["endpoint"] or cfg.get("backend", {}).get("endpoint") or "").strip()
            if ep and vm_args and vm_args[0] == "lease":
                be = resolve_backend(cfg, backend_name="http", endpoint=ep, token=g["api_token"])
                assert isinstance(be, HttpBackend)
                return _dispatch_remote_vm_lease(be, vm_args[1:], as_json=g["json"])
            if g["json"]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = int(vm.main(vm_args))
                out = buf.getvalue().strip()
                try:
                    parsed = json.loads(out)
                    _emit({"ok": rc == 0, "data": parsed}, as_json=True)
                except ValueError:
                    _emit({"ok": rc == 0, "output": out}, as_json=True)
                return rc
            return int(vm.main(vm_args))
        except BackendError as exc:
            if g["json"]:
                _emit({"ok": False, "error": str(exc), "exit_code": exc.exit_code}, as_json=True)
            else:
                print(f"error: {exc}", file=sys.stderr)
            return exc.exit_code
        except SystemExit as exc:
            if isinstance(exc.code, int):
                return exc.code
            msg = str(exc)
            code = _classify_vm_exit(msg)
            if g["json"]:
                _emit({"ok": False, "error": msg, "exit_code": code}, as_json=True)
            else:
                print(msg, file=sys.stderr)
            return code

    if rest and rest[0] == "inspect":
        sheet = _REPO_ROOT / "solidworks" / "sheet.py"
        if g["json"]:
            res = subprocess.run([sys.executable, str(sheet), *rest[1:]], text=True, capture_output=True)
            _emit(
                {"ok": res.returncode == 0, "exit_code": res.returncode, "stdout": res.stdout, "stderr": res.stderr},
                as_json=True,
            )
            return int(res.returncode)
        res = subprocess.run([sys.executable, str(sheet), *rest[1:]])
        return int(res.returncode)

    parser = build_parser(cfg)
    args = parser.parse_args(raw)

    try:
        if args.cmd == "contract":
            return _cmd_contract(cfg, args)
        if args.cmd == "doctor":
            return _cmd_doctor(cfg, args)
        if args.cmd == "job":
            return _cmd_job(cfg, args)
        if args.cmd == "review":
            return _cmd_review(args)
        if args.cmd == "friction":
            return _cmd_friction(cfg, args)
        if args.cmd == "audit":
            return _cmd_audit(cfg, args)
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
        msg = str(exc)
        code = _classify_vm_exit(msg)
        if getattr(args, "json", False):
            _emit({"ok": False, "error": msg, "exit_code": code}, as_json=True)
        else:
            print(f"error: {msg}", file=sys.stderr)
        return code


if __name__ == "__main__":
    sys.exit(main())
