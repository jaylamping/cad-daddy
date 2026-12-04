"""Fast unit tests for detached job runner, security boundaries, HTTP /v1 server, and `cad` CLI contract."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

import backends
import cli
import config
import jobs
import server
import vm


def _wait_terminal(backend, job_id: str, timeout_s: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        mf = backend.get_job(job_id)
        if mf["status"] in jobs.TERMINAL_STATES:
            return mf
        time.sleep(0.03)
    raise AssertionError(f"job {job_id} did not reach terminal state within {timeout_s}s")


def test_to_guest_path_maps_home_and_keeps_windows_paths():
    assert jobs.to_guest_path("/Users/alice/code/product/cad/build.py", host_home="/Users/alice") == r"Z:\code\product\cad\build.py"
    assert jobs.to_guest_path(r"Z:\code\cad-daddy\solidworks\selftest.py", host_home="/Users/alice") == r"Z:\code\cad-daddy\solidworks\selftest.py"
    assert jobs.to_guest_path(r"\\Mac\Home\code\part.py", host_home="/Users/alice") == r"\\Mac\Home\code\part.py"


def test_script_validation_blocks_flags_non_py_and_outside_roots(tmp_path: Path):
    allowed = [tmp_path / "workspace"]
    allowed[0].mkdir()
    good = allowed[0] / "build.py"
    good.write_text("print(1)\n", encoding="utf-8")
    outside = tmp_path / "escape.py"
    outside.write_text("print(2)\n", encoding="utf-8")

    assert jobs.validate_script_path(str(good), allowed_roots=allowed) == str(good)
    with pytest.raises(ValueError, match="interpreter options"):
        jobs.validate_script_path("-c", allowed_roots=allowed)
    with pytest.raises(ValueError, match="only .py"):
        jobs.validate_script_path(str(allowed[0] / "script.sh"), allowed_roots=allowed)
    with pytest.raises(ValueError, match="outside allowed script roots"):
        jobs.validate_script_path(str(outside), allowed_roots=allowed)


def test_idempotent_request_id_conflict_and_detached_local_job_lifecycle(tmp_path: Path, monkeypatch):
    logs_dir = tmp_path / "logs"
    scratch_dir = tmp_path / "scratch"
    monkeypatch.setenv("CAD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CAD_SCRATCH_DIR", str(scratch_dir))
    monkeypatch.setenv("CAD_ALLOWED_SCRIPT_ROOTS", str(tmp_path))

    script = tmp_path / "hello.py"
    script.write_text("import os, sys; print('hi', sys.argv[1], os.environ['CAD_JOB_ID'])\n", encoding="utf-8")

    cfg = config.load_config(include_user=False)
    be = backends.LocalBackend(cfg)

    mf1, created1 = be.submit_job(script=str(script), args=["world"], request_id="req-unique-1")
    mf2, created2 = be.submit_job(script=str(script), args=["world"], request_id="req-unique-1")
    assert created1 is True
    assert created2 is False
    assert mf2["job_id"] == mf1["job_id"]

    # Reusing the same request_id with different args MUST fail with EXIT_BUSY (conflict)
    with pytest.raises(backends.BackendError) as exc:
        be.submit_job(script=str(script), args=["other"], request_id="req-unique-1")
    assert exc.value.exit_code == backends.EXIT_BUSY

    done = _wait_terminal(be, mf1["job_id"])
    assert done["status"] == "succeeded"
    assert done["exit_code"] == 0
    assert done["cad_daddy_sha"]
    assert Path(done["scratch_dir"]).is_dir()

    log_data = be.get_logs(mf1["job_id"])
    assert any(f"hi world {mf1['job_id']}" in ln for ln in log_data["stdout"])

    events = [json.loads(ln) for ln in jobs.events_file(logs_dir).read_text(encoding="utf-8").splitlines()]
    names = [e["event"] for e in events]
    assert {"job_submitted", "job_started", "job_finished"} <= set(names)


def test_detached_job_beats_lease_cleans_token_and_supports_cancel(tmp_path: Path, monkeypatch):
    logs_dir = tmp_path / "logs"
    leases_dir = tmp_path / "leases"
    monkeypatch.setenv("CAD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CAD_SCRATCH_DIR", str(tmp_path / "scratch"))
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(leases_dir))
    monkeypatch.setenv("CAD_ALLOWED_SCRIPT_ROOTS", str(tmp_path))
    monkeypatch.setenv("CAD_JOB_HEARTBEAT_S", "0.05")
    monkeypatch.setenv("CAD_CANCEL_GRACE_S", "0.2")

    lease = vm.acquire_lease(leases_dir, "long-solve", thread_id="t-1", harness="t3-code", ttl_s=600)
    first_beat = lease["heartbeat_at"]

    script = tmp_path / "waiter.py"
    script.write_text("import time; print('ready', flush=True); time.sleep(10)\n", encoding="utf-8")

    cfg = config.load_config(include_user=False)
    be = backends.LocalBackend(cfg)
    mf, _ = be.submit_job(
        script=str(script),
        lease_id="long-solve",
        owner_token=lease["owner_token"],
        require_lease=True,
    )

    deadline = time.monotonic() + 3.0
    beat_seen = False
    while time.monotonic() < deadline:
        cur = vm.load_leases(leases_dir)[0]
        if cur["heartbeat_at"] > first_beat and not (jobs.job_dir(logs_dir, mf["job_id"]) / ".lease_token").exists():
            beat_seen = True
            break
        time.sleep(0.03)
    assert beat_seen, "runner did not beat lease or delete ephemeral .lease_token"

    raw_manifest = jobs.manifest_path(logs_dir, mf["job_id"]).read_text(encoding="utf-8")
    assert lease["owner_token"] not in raw_manifest

    cancel_res = be.cancel_job(mf["job_id"], reason="test cancel")
    assert cancel_res["cancel_requested"] is True
    done = _wait_terminal(be, mf["job_id"])
    assert done["status"] == "cancelled"


def test_stale_heartbeat_marks_job_lost(tmp_path: Path):
    logs_dir = tmp_path / "logs"
    mf, _ = jobs.create_job(logs_dir, script="demo.py", backend="parallels", now=1000.0)
    jobs.update_job(logs_dir, mf["job_id"], status="running", heartbeat_at=1000.0)
    reconciled = jobs.read_job(logs_dir, mf["job_id"], now=2000.0)
    assert reconciled is not None
    assert reconciled["status"] == "lost"


def test_http_server_security_leases_and_remote_backend_roundtrip(tmp_path: Path, monkeypatch):
    logs_dir = tmp_path / "logs"
    leases_dir = tmp_path / "leases"
    monkeypatch.setenv("CAD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CAD_SCRATCH_DIR", str(tmp_path / "scratch"))
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(leases_dir))
    monkeypatch.setenv("CAD_ALLOWED_SCRIPT_ROOTS", str(tmp_path))

    script = tmp_path / "ok.py"
    script.write_text("print('remote-ok')\n", encoding="utf-8")

    cfg = config.load_config(include_user=False)
    local_be = backends.LocalBackend(cfg)

    # Non-loopback bind without auth MUST be refused
    with pytest.raises(ValueError, match="non-loopback"):
        server.make_server("0.0.0.0", 0, backend=local_be, cfg=cfg, api_token="")

    srv = server.make_server("127.0.0.1", 0, backend=local_be, cfg=cfg, api_token="secret-tok-123")
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        endpoint = f"http://127.0.0.1:{port}"
        bad_client = backends.HttpBackend(endpoint, token="wrong-token")
        with pytest.raises(backends.BackendError, match="403"):
            bad_client.health()

        good_client = backends.HttpBackend(endpoint, token="secret-tok-123")
        h = good_client.health()
        assert h["ok"] is True
        assert h["backend"] == "local"

        # Remote POST /v1/jobs without lease MUST be rejected (409 / EXIT_BUSY)
        with pytest.raises(backends.BackendError) as no_lease_exc:
            good_client.submit_job(script=str(script), allow_no_lease=True)
        assert no_lease_exc.value.exit_code == backends.EXIT_BUSY

        # Acquire a remote lease through /v1/leases
        lease = good_client.acquire_lease(lease_id="remote-job", thread_id="t-remote", harness="ci")

        # Remote `-c` interpreter flag MUST be rejected (400 / EXIT_USAGE)
        with pytest.raises(backends.BackendError) as flag_exc:
            good_client.submit_job(script="-c", args=["print(1)"], lease_id="remote-job", owner_token=lease["owner_token"])
        assert flag_exc.value.exit_code == backends.EXIT_USAGE

        mf, created = good_client.submit_job(
            script=str(script),
            request_id="http-req-1",
            lease_id="remote-job",
            owner_token=lease["owner_token"],
        )
        assert created is True
        mf_dup, created_dup = good_client.submit_job(
            script=str(script),
            request_id="http-req-1",
            lease_id="remote-job",
            owner_token=lease["owner_token"],
        )
        assert created_dup is False
        assert mf_dup["job_id"] == mf["job_id"]

        done = _wait_terminal(good_client, mf["job_id"])
        assert done["status"] == "succeeded"
        logs = good_client.get_logs(mf["job_id"])
        assert "remote-ok" in "\n".join(logs["stdout"])
        assert any(j["job_id"] == mf["job_id"] for j in good_client.list_jobs(limit=5))

        # Release lease cleanly via X-Lease-Token header
        rel = good_client.release_lease("remote-job", owner_token=lease["owner_token"])
        assert rel["released"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_contract_tunnel_and_global_json_flag_parsing(tmp_path: Path, monkeypatch, capsys):
    rc = cli.main(["contract", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert data["contract_version"] == cli.CONTRACT_VERSION
    assert "5" in data["exit_codes"]
    assert "lost" in data["job_statuses"]

    # Confirm `cad tunnel up --port 8443` parses cleanly (no exit 2)
    cfg = config.load_config(include_user=False)
    parsed = cli.build_parser(cfg).parse_args(["tunnel", "up", "--port", "8443", "--path", "/cad"])
    assert parsed.tunnel_cmd == "up"
    assert parsed.port == 8443
    assert parsed.path == "/cad"

    # Confirm `cad --json vm lease list` parses and wraps in JSON envelope
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(tmp_path / "leases"))
    rc2 = cli.main(["--json", "vm", "lease", "list"])
    assert rc2 == 0
    vm_out = json.loads(capsys.readouterr().out)
    assert vm_out["ok"] is True


def test_validate_script_cwd_win_allowlist_and_nonterminal_reconcile(tmp_path: Path):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    (outside / "evil.py").write_text("print(1)\n", encoding="utf-8")
    (allowed / "good.py").write_text("print(2)\n", encoding="utf-8")

    # Relative script resolved against caller `cwd`, not server working dir
    with pytest.raises(ValueError, match="outside allowed script roots"):
        jobs.validate_script_path("evil.py", cwd=str(outside), allowed_roots=[allowed])
    resolved = jobs.validate_script_path("good.py", cwd=str(allowed), allowed_roots=[allowed])
    assert Path(resolved) == (allowed / "good.py").resolve()

    # Non-share Windows script path rejected on macOS/POSIX when allowlist is active
    if os.name != "nt":
        with pytest.raises(ValueError, match="share drive"):
            jobs.validate_script_path(r"C:\Windows\Temp\evil.py", allowed_roots=[allowed])

    # update_job_if_nonterminal must never overwrite a committed `succeeded` job with `lost`
    logs_dir = tmp_path / "logs"
    mf, _ = jobs.create_job(logs_dir, script=str(allowed / "good.py"), backend="local")
    jobs.update_job(logs_dir, mf["job_id"], status="succeeded", exit_code=0)
    after, changed = jobs.update_job_if_nonterminal(logs_dir, mf["job_id"], status="lost", error="stale")
    assert changed is False
    assert after["status"] == "succeeded"
    assert after["exit_code"] == 0
