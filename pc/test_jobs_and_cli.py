"""Fast unit tests for detached job runner, pluggable backends, HTTP /v1 server, and `cad` CLI contract."""

from __future__ import annotations

import json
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
    assert jobs.to_guest_path("/Users/joseph/code/roark/cad/build.py", host_home="/Users/joseph") == r"Z:\code\roark\cad\build.py"
    assert jobs.to_guest_path(r"Z:\code\cad-daddy\solidworks\selftest.py", host_home="/Users/joseph") == r"Z:\code\cad-daddy\solidworks\selftest.py"
    assert jobs.to_guest_path(r"\\Mac\Home\code\part.py", host_home="/Users/joseph") == r"\\Mac\Home\code\part.py"


def test_idempotent_request_id_and_detached_local_job_lifecycle(tmp_path: Path, monkeypatch):
    logs_dir = tmp_path / "logs"
    scratch_dir = tmp_path / "scratch"
    monkeypatch.setenv("CAD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CAD_SCRATCH_DIR", str(scratch_dir))

    script = tmp_path / "hello.py"
    script.write_text("import os, sys; print('hi', sys.argv[1], os.environ['CAD_JOB_ID'])\n", encoding="utf-8")

    cfg = config.load_config()
    be = backends.LocalBackend(cfg)

    mf1, created1 = be.submit_job(script=str(script), args=["world"], request_id="req-unique-1")
    mf2, created2 = be.submit_job(script=str(script), args=["world"], request_id="req-unique-1")
    assert created1 is True
    assert created2 is False
    assert mf2["job_id"] == mf1["job_id"]

    done = _wait_terminal(be, mf1["job_id"])
    assert done["status"] == "succeeded"
    assert done["exit_code"] == 0
    assert done["cad_daddy_sha"]
    assert Path(done["scratch_dir"]).is_dir()

    log_data = be.get_logs(mf1["job_id"])
    assert any(f"hi world {mf1['job_id']}" in ln for ln in log_data["stdout"])

    events = [json.loads(ln) for ln in jobs.events_file(logs_dir).read_text(encoding="utf-8").splitlines()]
    names = [e["event"] for e in events]
    assert "job_submitted" in names
    assert "job_started" in names
    assert "job_finished" in names


def test_detached_job_beats_lease_cleans_token_and_supports_cancel(tmp_path: Path, monkeypatch):
    logs_dir = tmp_path / "logs"
    leases_dir = tmp_path / "leases"
    monkeypatch.setenv("CAD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CAD_SCRATCH_DIR", str(tmp_path / "scratch"))
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(leases_dir))
    monkeypatch.setenv("CAD_JOB_HEARTBEAT_S", "0.05")

    lease = vm.acquire_lease(leases_dir, "long-solve", thread_id="t-1", harness="t3-code", ttl_s=600)
    first_beat = lease["heartbeat_at"]

    script = tmp_path / "waiter.py"
    script.write_text("import time; print('ready', flush=True); time.sleep(10)\n", encoding="utf-8")

    cfg = config.load_config()
    be = backends.LocalBackend(cfg)
    mf, _ = be.submit_job(
        script=str(script),
        lease_id="long-solve",
        owner_token=lease["owner_token"],
    )

    # Wait briefly until runner starts, deletes .lease_token, and beats the lease at least once
    deadline = time.monotonic() + 3.0
    beat_seen = False
    while time.monotonic() < deadline:
        cur = vm.load_leases(leases_dir)[0]
        if cur["heartbeat_at"] > first_beat and not (jobs.job_dir(logs_dir, mf["job_id"]) / ".lease_token").exists():
            beat_seen = True
            break
        time.sleep(0.03)
    assert beat_seen, "runner did not beat lease or delete ephemeral .lease_token"

    # Manifest must never store owner_token
    raw_manifest = jobs.manifest_path(logs_dir, mf["job_id"]).read_text(encoding="utf-8")
    assert lease["owner_token"] not in raw_manifest

    cancel_res = be.cancel_job(mf["job_id"], reason="test cancel")
    assert cancel_res["cancel_requested"] is True
    done = _wait_terminal(be, mf["job_id"])
    assert done["status"] == "cancelled"


def test_http_server_auth_and_remote_backend_roundtrip(tmp_path: Path, monkeypatch):
    logs_dir = tmp_path / "logs"
    leases_dir = tmp_path / "leases"
    monkeypatch.setenv("CAD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CAD_SCRATCH_DIR", str(tmp_path / "scratch"))
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(leases_dir))

    script = tmp_path / "ok.py"
    script.write_text("print('remote-ok')\n", encoding="utf-8")

    cfg = config.load_config()
    local_be = backends.LocalBackend(cfg)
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

        mf, created = good_client.submit_job(script=str(script), request_id="http-req-1", allow_no_lease=True)
        assert created is True
        mf_dup, created_dup = good_client.submit_job(script=str(script), request_id="http-req-1", allow_no_lease=True)
        assert created_dup is False
        assert mf_dup["job_id"] == mf["job_id"]

        done = _wait_terminal(good_client, mf["job_id"])
        assert done["status"] == "succeeded"
        logs = good_client.get_logs(mf["job_id"])
        assert "remote-ok" in "\n".join(logs["stdout"])
        assert any(j["job_id"] == mf["job_id"] for j in good_client.list_jobs(limit=5))
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_contract_json(capsys):
    rc = cli.main(["contract", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert data["schema_version"] == jobs.SCHEMA_VERSION
    assert "0" in data["exit_codes"]
    assert "3" in data["exit_codes"]
    assert "GET  /v1/health" in data["http_v1_api"]["endpoints"]
