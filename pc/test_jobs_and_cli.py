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


def test_parallels_propagates_allowed_roots_and_records_launch_failure_event(tmp_path: Path, monkeypatch):
    import subprocess
    import job_runner

    logs_dir = tmp_path / "logs"
    leases_dir = tmp_path / "leases"
    sibling_repo = tmp_path / "roark-wt-left-arm"
    script = sibling_repo / "cad" / "scripts" / "demo.py"
    script.parent.mkdir(parents=True)
    script.write_text("print('sibling-ok')\n", encoding="utf-8")

    monkeypatch.setenv("CAD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CAD_SCRATCH_DIR", str(tmp_path / "scratch"))
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(leases_dir))
    monkeypatch.setenv("CAD_ALLOWED_SCRIPT_ROOTS", str(sibling_repo))

    lease = vm.acquire_lease(leases_dir, "audit-test", thread_id="t-audit", harness="t3-code", ttl_s=600)
    cfg = config.load_config(include_user=False)
    be = backends.ParallelsBackend(cfg)

    # Simulate host $HOME == tmp_path on POSIX (on Windows, native C:\... paths are preserved by to_guest_path)
    orig_to_guest = jobs.to_guest_path
    monkeypatch.setattr(jobs, "to_guest_path", lambda p, **kw: orig_to_guest(p, host_home=tmp_path, **kw))
    expected_guest_root = orig_to_guest(str(sibling_repo.resolve()), host_home=tmp_path, share_drive=be.share_drive).rstrip("\\")
    monkeypatch.setattr(vm, "vm_info", lambda name: {"state": "running", "name": name})

    # 1. Launch failure marks finished_at, emits job_failed (stage=launch), and keeps request_id retryable
    seen_cmds: list[tuple[str, ...]] = []

    def fail_prlctl(*args: str, check: bool = True, capture: bool = True):
        seen_cmds.append(args)
        return subprocess.CompletedProcess(list(args), 1, stdout="", stderr="PrlJob_GetRetCode: Invalid argument.")

    monkeypatch.setattr(vm, "_prlctl", fail_prlctl)
    with pytest.raises(backends.BackendError) as exc:
        be.submit_job(
            script=str(script),
            cwd=str(sibling_repo),
            request_id="req-launch-retry",
            lease_id="audit-test",
            owner_token=lease["owner_token"],
        )
    assert exc.value.exit_code == backends.EXIT_UNAVAILABLE
    assert len(seen_cmds) == 2
    assert seen_cmds[0][3] == "wscript.exe"
    assert seen_cmds[1][3:6] == ("cmd.exe", "/v:off", "/c")
    cmd_line = seen_cmds[1][-1]
    assert f'--allowed-root "{expected_guest_root}"' in cmd_line

    failed_jobs = jobs.list_jobs(logs_dir, limit=5)
    assert len(failed_jobs) == 1
    vbs_text = (jobs.job_dir(logs_dir, failed_jobs[0]["job_id"]) / "launch.vbs").read_text(encoding="utf-16")
    assert f'--allowed-root ""{expected_guest_root}""' in vbs_text
    assert failed_jobs[0]["status"] == "failed"
    assert failed_jobs[0]["started_at"] is None
    assert failed_jobs[0]["finished_at"] is not None
    events = [json.loads(ln) for ln in jobs.events_file(logs_dir).read_text(encoding="utf-8").splitlines()]
    launch_fails = [e for e in events if e["event"] == "job_failed" and e["job_id"] == failed_jobs[0]["job_id"]]
    assert len(launch_fails) == 1
    assert launch_fails[0]["stage"] == "launch"

    # 1b. Launcher OSError and exit-0 fallback without PID/lock BOTH mark failed + emit job_failed (never stranded)
    before_ids = {p.name for p in (logs_dir / "jobs").iterdir() if p.is_dir()}
    monkeypatch.setattr(vm, "_prlctl", lambda *a, **kw: (_ for _ in ()).throw(OSError("prlctl vanished")))
    with pytest.raises(backends.BackendError, match="prlctl vanished"):
        be.submit_job(script=str(script), cwd=str(sibling_repo), lease_id="audit-test", owner_token=lease["owner_token"])
    oserr_id = next(iter({p.name for p in (logs_dir / "jobs").iterdir() if p.is_dir()} - before_ids))
    oserr_mf = jobs.read_job(logs_dir, oserr_id)
    assert oserr_mf["status"] == "failed" and oserr_mf["finished_at"] is not None
    assert not (jobs.job_dir(logs_dir, oserr_id) / ".lease_token").exists()

    before_ids = {p.name for p in (logs_dir / "jobs").iterdir() if p.is_dir()}
    monkeypatch.setattr(backends.time, "sleep", lambda _: None)
    orig_mono = backends.time.monotonic
    ticks = iter([0.0, 10.0, 20.0])
    monkeypatch.setattr(backends.time, "monotonic", lambda: next(ticks, 30.0))
    monkeypatch.setattr(vm, "_prlctl", lambda *a, **kw: subprocess.CompletedProcess(list(a), 0, stdout="", stderr=""))
    with pytest.raises(backends.BackendError, match="without reporting a PID or claiming the job"):
        be.submit_job(script=str(script), cwd=str(sibling_repo), lease_id="audit-test", owner_token=lease["owner_token"])
    monkeypatch.setattr(backends.time, "monotonic", orig_mono)
    nopid_id = next(iter({p.name for p in (logs_dir / "jobs").iterdir() if p.is_dir()} - before_ids))
    nopid_mf = jobs.read_job(logs_dir, nopid_id)
    assert nopid_mf["status"] == "failed" and nopid_mf["finished_at"] is not None
    assert not (jobs.job_dir(logs_dir, nopid_id) / ".lease_token").exists()

    # 1c. Folder containing paired '%TEMP%' is preserved and routed directly to python (skipping WSH & cmd.exe)
    pct_repo = tmp_path / "arm_%TEMP%_test"
    pct_script = pct_repo / "run.py"
    pct_repo.mkdir()
    pct_script.write_text("print(1)\n", encoding="utf-8")
    monkeypatch.setenv("CAD_ALLOWED_SCRIPT_ROOTS", str(pct_repo))
    be_pct = backends.ParallelsBackend(config.load_config(include_user=False))
    pct_calls: list[tuple[str, ...]] = []

    def pct_prlctl(*args: str, **kw):
        pct_calls.append(args)
        return subprocess.CompletedProcess(list(args), 0, stdout="4545\n", stderr="")

    monkeypatch.setattr(vm, "_prlctl", pct_prlctl)
    mf_pct, _ = be_pct.submit_job(script=str(pct_script), cwd=str(pct_repo), lease_id="audit-test", owner_token=lease["owner_token"])
    assert mf_pct["runner_pid"] == 4545
    assert len(pct_calls) == 1
    assert pct_calls[0][3] == "python"
    assert any("%TEMP%" in a for a in pct_calls[0])
    assert not (jobs.job_dir(logs_dir, mf_pct["job_id"]) / "launch.vbs").exists()
    monkeypatch.setenv("CAD_ALLOWED_SCRIPT_ROOTS", str(sibling_repo))

    # 2. Retrying the same request_id succeeds cleanly after a pre-start launch failure
    seen_before = {p.name for p in (logs_dir / "jobs").iterdir() if p.is_dir()}

    def ok_wscript(*args: str, **kw):
        new_jdirs = [p for p in (logs_dir / "jobs").iterdir() if p.is_dir() and p.name not in seen_before]
        (new_jdirs[0] / "runner_detach.pid").write_text("7777\n", encoding="utf-8")
        return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")

    monkeypatch.setattr(vm, "_prlctl", ok_wscript)
    mf2, created2 = be.submit_job(
        script=str(script),
        cwd=str(sibling_repo),
        request_id="req-launch-retry",
        lease_id="audit-test",
        owner_token=lease["owner_token"],
    )
    assert created2 is True
    assert mf2["job_id"] != failed_jobs[0]["job_id"]
    assert mf2["runner_pid"] == 7777

    # 3. job_runner.run_job honors explicit --allowed-root even when runner CWD is elsewhere, and rejects outside scripts
    other_dir = tmp_path / "elsewhere"
    other_dir.mkdir()
    outside_script = tmp_path / "outside.py"
    outside_script.write_text("print('nope')\n", encoding="utf-8")
    monkeypatch.delenv("CAD_ALLOWED_SCRIPT_ROOTS", raising=False)
    monkeypatch.chdir(other_dir)

    mf_ok, _ = jobs.create_job(logs_dir, script=str(script), cwd=str(sibling_repo), backend="local")
    rc_ok = job_runner.run_job(jobs.job_dir(logs_dir, mf_ok["job_id"]), logs_dir, allowed_roots=[sibling_repo])
    assert rc_ok == 0
    assert jobs.read_job(logs_dir, mf_ok["job_id"])["status"] == "succeeded"

    mf_bad, _ = jobs.create_job(logs_dir, script=str(outside_script), cwd=str(sibling_repo), backend="local")
    rc_bad = job_runner.run_job(jobs.job_dir(logs_dir, mf_bad["job_id"]), logs_dir, allowed_roots=[sibling_repo])
    assert rc_bad == 2
    bad_done = jobs.read_job(logs_dir, mf_bad["job_id"])
    assert bad_done["status"] == "failed"
    assert "outside allowed script roots" in bad_done["error"]


def test_windows_python_helpers_and_parallels_pythonw_launch(tmp_path: Path, monkeypatch):
    import subprocess
    import job_runner

    py_dir = tmp_path / "py"
    py_dir.mkdir()
    py_exe = py_dir / "python.exe"
    pyw_exe = py_dir / "pythonw.exe"
    py_exe.write_bytes(b"")
    pyw_exe.write_bytes(b"")

    assert job_runner._windows_python_for_detached(str(py_exe), _is_nt=True) == str(pyw_exe)
    assert job_runner._windows_console_python(str(pyw_exe), _is_nt=True) == str(py_exe)
    assert job_runner._windows_console_python(str(py_exe), _is_nt=True) == str(py_exe)

    # ParallelsBackend.submit_job should prefer System32 wscript.exe (writing launch.vbs & reading runner_detach.pid)
    # and fall back to cmd.exe when wscript fails.
    logs_dir = tmp_path / "logs"
    scratch_dir = tmp_path / "scratch"
    leases_dir = tmp_path / "leases"
    script = tmp_path / "demo.py"
    script.write_text("print(1)\n", encoding="utf-8")
    monkeypatch.setenv("CAD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CAD_SCRATCH_DIR", str(scratch_dir))
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(leases_dir))
    monkeypatch.setenv("CAD_ALLOWED_SCRIPT_ROOTS", str(tmp_path))

    lease = vm.acquire_lease(leases_dir, "test-pw", thread_id="t-pw", harness="t3-code", ttl_s=600)
    cfg = config.load_config(include_user=False)
    be = backends.ParallelsBackend(cfg)
    calls: list[tuple[str, ...]] = []

    def fake_prlctl(*args: str, check: bool = True, capture: bool = True):
        calls.append(args)
        if args[3] == "wscript.exe":
            jdirs = sorted((logs_dir / "jobs").iterdir())
            assert (jdirs[-1] / "launch.vbs").is_file()
            (jdirs[-1] / "runner_detach.pid").write_text("4242\n", encoding="utf-8")
            return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")
        return subprocess.CompletedProcess(list(args), 0, stdout="9999\n", stderr="")

    monkeypatch.setattr(vm, "vm_info", lambda name: {"state": "running", "name": name})
    monkeypatch.setattr(vm, "_prlctl", fake_prlctl)
    monkeypatch.setattr(jobs, "to_guest_path", lambda p, share_drive="Z:": r"Z:\mapped\\" + Path(p).name)

    mf, created = be.submit_job(script=str(script), lease_id="test-pw", owner_token=lease["owner_token"])
    assert created is True
    assert len(calls) == 1
    assert calls[0][3] == "wscript.exe"
    assert mf["runner_pid"] == 4242

    # Fallback to cmd.exe when wscript.exe returns non-zero
    calls.clear()

    def fake_prlctl_fallback(*args: str, check: bool = True, capture: bool = True):
        calls.append(args)
        if args[3] == "wscript.exe":
            return subprocess.CompletedProcess(list(args), 1, stdout="", stderr="not found")
        return subprocess.CompletedProcess(list(args), 0, stdout="5353\n", stderr="")

    monkeypatch.setattr(vm, "_prlctl", fake_prlctl_fallback)
    mf2, created2 = be.submit_job(script=str(script), lease_id="test-pw", owner_token=lease["owner_token"])
    assert created2 is True
    assert len(calls) == 2
    assert calls[0][3] == "wscript.exe"
    assert calls[1][3] == "cmd.exe"
    assert mf2["runner_pid"] == 5353

    # _read_valid_pid rejects invalid UTF-8/embedded non-ASCII, Unicode digits ('²'), oversized strings, zero, and garbage
    bad_utf8 = tmp_path / "bad_utf8.pid"
    bad_utf8.write_bytes(b"70\xff01\n")
    assert backends._read_valid_pid(bad_utf8) is None
    bad_huge = tmp_path / "bad_huge.pid"
    bad_huge.write_text("9" * 4301 + "\n", encoding="utf-8")
    assert backends._read_valid_pid(bad_huge) is None
    bad_uni = tmp_path / "bad_uni.pid"
    bad_uni.write_text("²\n", encoding="utf-8")
    assert backends._read_valid_pid(bad_uni) is None
    bad_zero = tmp_path / "bad_zero.pid"
    bad_zero.write_text("0\n", encoding="utf-8")
    assert backends._read_valid_pid(bad_zero) is None

    # Empty/non-numeric runner_detach.pid is NOT accepted as acknowledgment and falls back cleanly
    calls.clear()
    seen_before = {p.name for p in (logs_dir / "jobs").iterdir() if p.is_dir()}

    def fake_prlctl_corrupt_pid(*args: str, check: bool = True, capture: bool = True):
        calls.append(args)
        if args[3] == "wscript.exe":
            new_jdirs = [p for p in (logs_dir / "jobs").iterdir() if p.is_dir() and p.name not in seen_before]
            (new_jdirs[0] / "runner_detach.pid").write_bytes(b"\xff\xb2\n")
            return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")
        return subprocess.CompletedProcess(list(args), 0, stdout="6464\n", stderr="")

    monkeypatch.setattr(vm, "_prlctl", fake_prlctl_corrupt_pid)
    monkeypatch.setattr(backends.time, "sleep", lambda _: None)
    orig_mono = backends.time.monotonic
    # Allow at least one polling iteration inside the while loop before timing out
    ticks = iter([0.0, 1.0, 10.0])
    monkeypatch.setattr(backends.time, "monotonic", lambda: next(ticks, 30.0))
    mf3, _ = be.submit_job(script=str(script), lease_id="test-pw", owner_token=lease["owner_token"])
    monkeypatch.setattr(backends.time, "monotonic", orig_mono)
    assert len(calls) == 2
    assert mf3["runner_pid"] == 6464

    # Even if wscript.exe returns non-zero, if .runner.lock already exists, skip cmd.exe fallback and keep job running
    calls.clear()
    seen_before = {p.name for p in (logs_dir / "jobs").iterdir() if p.is_dir()}

    def fake_prlctl_already_claimed(*args: str, check: bool = True, capture: bool = True):
        calls.append(args)
        new_jdirs = [p for p in (logs_dir / "jobs").iterdir() if p.is_dir() and p.name not in seen_before]
        (new_jdirs[0] / ".runner.lock").write_text("7001\n", encoding="utf-8")
        (new_jdirs[0] / "runner_detach.pid").write_text("7001\n", encoding="utf-8")
        return subprocess.CompletedProcess(list(args), 1, stdout="", stderr="wscript timeout")

    monkeypatch.setattr(vm, "_prlctl", fake_prlctl_already_claimed)
    mf4, _ = be.submit_job(script=str(script), lease_id="test-pw", owner_token=lease["owner_token"])
    assert len(calls) == 1
    assert calls[0][3] == "wscript.exe"
    assert mf4["runner_pid"] == 7001
    assert mf4["status"] != "failed"

    # job_runner.run_job is idempotent: a second runner invocation on the same job_dir is a no-op
    counter_file = tmp_path / "run_count.txt"
    counter_script = tmp_path / "inc.py"
    counter_script.write_text(
        f"from pathlib import Path\np = Path({str(counter_file)!r})\n"
        "p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))\n",
        encoding="utf-8",
    )
    mf_once, _ = jobs.create_job(logs_dir, script=str(counter_script), backend="local")
    jdir_once = jobs.job_dir(logs_dir, mf_once["job_id"])
    assert job_runner.run_job(jdir_once, logs_dir) == 0
    assert job_runner.run_job(jdir_once, logs_dir) == 0
    assert counter_file.read_text(encoding="utf-8") == "1"

    # launch.vbs write failure cleans up .lease_token and marks job failed instead of stranding it
    orig_write_text = Path.write_text

    def fail_vbs_write(self: Path, *a, **kw):
        if self.name == "launch.vbs":
            raise OSError("disk full")
        return orig_write_text(self, *a, **kw)

    before_ids = {p.name for p in (logs_dir / "jobs").iterdir() if p.is_dir()}
    monkeypatch.setattr(Path, "write_text", fail_vbs_write)
    with pytest.raises(backends.BackendError, match="failed to write guest launcher script"):
        be.submit_job(script=str(script), lease_id="test-pw", owner_token=lease["owner_token"])
    monkeypatch.setattr(Path, "write_text", orig_write_text)
    after_ids = {p.name for p in (logs_dir / "jobs").iterdir() if p.is_dir()} - before_ids
    assert len(after_ids) == 1
    failed_id = next(iter(after_ids))
    failed_mf = jobs.read_job(logs_dir, failed_id)
    assert failed_mf["status"] == "failed"
    assert not (jobs.job_dir(logs_dir, failed_id) / ".lease_token").exists()

    # Windows cancel fallback kills full descendant tree when CTRL_BREAK_EVENT fails
    killed_pids: list[int] = []

    class FakeProc:
        pid = 8888
        returncode = 1

        def send_signal(self, sig):
            raise OSError("no console")

        def terminate(self):
            pass

        def kill(self):
            pass

        def poll(self):
            return 1

        def wait(self, timeout=None):
            return 1

    monkeypatch.setattr(job_runner.os, "name", "nt", raising=False)
    monkeypatch.setattr(job_runner.signal, "CTRL_BREAK_EVENT", 1, raising=False)
    monkeypatch.setattr(job_runner, "_kill_windows_tree", lambda p: killed_pids.append(p))
    exited, forced = job_runner._terminate_child_gracefully(FakeProc(), grace_s=0.05)
    assert exited is True
    assert forced is True
    assert killed_pids == [8888]

    # _kill_windows_tree escalates to taskkill for surviving descendants returned by psutil.wait_procs
    monkeypatch.undo()
    taskkill_cmds: list[list[str]] = []

    class FakeChild:
        pid = 9002

        def kill(self):
            pass

    class FakeRoot:
        pid = 9001

        def children(self, recursive=True):
            return [FakeChild()]

        def kill(self):
            pass

    import psutil as _psutil

    monkeypatch.setattr(_psutil, "Process", lambda p: FakeRoot())
    monkeypatch.setattr(_psutil, "wait_procs", lambda targets, timeout=5.0: ([], [FakeChild()]))
    monkeypatch.setattr(
        job_runner.subprocess,
        "run",
        lambda cmd, **kw: (taskkill_cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0)),
    )
    job_runner._kill_windows_tree(9001)
    assert any("9002" in c for c in taskkill_cmds)


def test_job_runner_injects_cad_daddy_root_without_overriding_explicit_value(tmp_path: Path, monkeypatch):
    import job_runner

    logs_dir = tmp_path / "logs"
    scratch_dir = tmp_path / "scratch"
    script = tmp_path / "print_root.py"
    script.write_text(
        "import os; print(repr(os.environ.get('CAD_DADDY_ROOT')))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CAD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CAD_SCRATCH_DIR", str(scratch_dir))
    monkeypatch.setenv("CAD_ALLOWED_SCRIPT_ROOTS", str(tmp_path))

    def _run_once() -> str:
        mf, _ = jobs.create_job(logs_dir, script=str(script), cwd=str(tmp_path), backend="local")
        jdir = jobs.job_dir(logs_dir, mf["job_id"])
        rc = job_runner.run_job(jdir, logs_dir, allowed_roots=[tmp_path])
        assert rc == 0
        return (jdir / "stdout.log").read_text(encoding="utf-8").strip()

    # 1. Unset CAD_DADDY_ROOT defaults to the running cad-daddy checkout root.
    monkeypatch.delenv("CAD_DADDY_ROOT", raising=False)
    expected_root = str(Path(job_runner.__file__).resolve().parents[1])
    assert _run_once() == repr(expected_root)

    # 2. Whitespace-only CAD_DADDY_ROOT also falls back to the running checkout root.
    monkeypatch.setenv("CAD_DADDY_ROOT", "   ")
    assert _run_once() == repr(expected_root)

    # 3. Explicit CAD_DADDY_ROOT is preserved verbatim.
    custom_root = str(tmp_path / "custom-cad-daddy")
    monkeypatch.setenv("CAD_DADDY_ROOT", custom_root)
    assert _run_once() == repr(custom_root)

    # 4. Non-editable site-packages layout (pc/ + solidworks/sw_instance.py without cad_daddy.toml) stays unset.
    site_pkgs = tmp_path / "site-packages"
    (site_pkgs / "pc").mkdir(parents=True)
    (site_pkgs / "solidworks").mkdir(parents=True)
    (site_pkgs / "solidworks" / "sw_instance.py").write_text("", encoding="utf-8")
    monkeypatch.delenv("CAD_DADDY_ROOT", raising=False)
    monkeypatch.setattr(job_runner, "_REPO_ROOT", site_pkgs)
    assert _run_once() == repr(None)

    # 5. Probe OSError (e.g. PermissionError / share I/O failure) degrades cleanly without wedging job in running.
    unreadable_root = tmp_path / "unreadable-checkout"
    orig_is_file = Path.is_file

    def _flaky_is_file(self: Path) -> bool:
        if self == unreadable_root or unreadable_root in self.parents:
            raise PermissionError("simulated share probe failure")
        return orig_is_file(self)

    monkeypatch.setattr(job_runner, "_REPO_ROOT", unreadable_root)
    monkeypatch.setattr(Path, "is_file", _flaky_is_file)
    assert _run_once() == repr(None)
    monkeypatch.setattr(Path, "is_file", orig_is_file)

    # 6. CLI contract advertises CAD_DADDY_ROOT among injected_job_env_vars.
    contract = cli.build_contract(config.load_config(include_user=False))
    assert "CAD_DADDY_ROOT" in contract["injected_job_env_vars"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", 0.0),
        ("-0", 0.0),
        ("0.25", 0.25),
        ("5.0", 5.0),
        ("60", 60.0),
        ("600", 60.0),
        ("4294967.295", 60.0),
        ("1e9", 60.0),
        ("1e308", 60.0),
        ("-1", 5.0),
        ("nan", 5.0),
        ("inf", 5.0),
        ("-inf", 5.0),
        ("not-a-number", 5.0),
        ("", 5.0),
    ],
)
def test_cancel_cleanup_wait_s_clamps_and_sanitizes(monkeypatch, raw: str, expected: float):
    import job_runner

    monkeypatch.setenv("CAD_CANCEL_CLEANUP_WAIT_S", raw)
    assert job_runner._cancel_cleanup_wait_s() == pytest.approx(expected)
    assert job_runner._cancel_cleanup_wait_s(raw) == pytest.approx(expected)  # type: ignore[arg-type]


def test_cancel_cleanup_real_subprocess_fast_and_detached(tmp_path: Path, monkeypatch):
    """Exercise real OS subprocess spawning, handle inheritance, fast log unlink, and detached log persistence."""
    import psutil
    import job_runner

    logs_dir = tmp_path / "logs"
    job_id = "20261208-061014-realproc"
    job_dir = logs_dir / "jobs" / job_id
    job_dir.mkdir(parents=True)

    fake_sw_dir = tmp_path / "solidworks"
    fake_sw_dir.mkdir()
    monkeypatch.setattr(jobs, "git_sha", lambda *a, **kw: "deadbeef1234")
    monkeypatch.setattr(job_runner, "_SW_DIR", fake_sw_dir)

    # 1. Fast-exiting real child: stdout/stderr captured and temp log unlinked cleanly.
    (fake_sw_dir / "sw_kill.py").write_text(
        "import sys\nprint('fast-out', ' '.join(sys.argv[1:]))\nprint('fast-err', file=sys.stderr)\n",
        encoding="utf-8",
    )
    job_runner._cleanup_orphaned_cad_after_force_kill(
        logs_dir, job_id, wait_s=5.0, _is_nt=True, _use_win_flags=(os.name == "nt")
    )
    events = [json.loads(ln) for ln in (logs_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(events) == 1
    assert events[0]["event"] == "cad_cancel_cleanup"
    assert events[0]["still_running"] is False
    assert events[0]["detached"] is False
    assert events[0]["rc"] == 0
    assert "fast-out" in events[0]["output"]
    assert "--skip-live-owners" in events[0]["output"]
    assert "fast-err" in events[0]["output"]
    assert list(job_dir.glob("cad_cancel_cleanup_*.log")) == []

    # 2. Slow-running real child: helper detaches after grace window, child keeps running and writes to kept log.
    marker = tmp_path / "after_detach.flag"
    (fake_sw_dir / "sw_kill.py").write_text(
        "import pathlib, time\n"
        "print('started-watch', flush=True)\n"
        "time.sleep(0.35)\n"
        "print('after-detach-line', flush=True)\n"
        f"pathlib.Path({str(marker)!r}).write_text('done', encoding='utf-8')\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    job_runner._cleanup_orphaned_cad_after_force_kill(
        logs_dir, job_id, wait_s=0.1, _is_nt=True, _use_win_flags=(os.name == "nt")
    )
    events = [json.loads(ln) for ln in (logs_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    ev = events[-1]
    child_pid = int(ev["cleanup_pid"])
    try:
        assert ev["event"] == "cad_cancel_cleanup"
        assert ev["still_running"] is True
        assert ev["detached"] is True
        assert ev["output"] == ""
        assert isinstance(ev["cleanup_started_at"], float)
        kept_log = Path(ev["log"])
        assert kept_log.parent == job_dir
        assert kept_log.is_file()
        assert psutil.pid_exists(child_pid)

        deadline = time.monotonic() + 5.0
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.is_file()
        log_text = kept_log.read_text(encoding="utf-8")
        assert "started-watch" in log_text
        assert "after-detach-line" in log_text
    finally:
        try:
            p = psutil.Process(child_pid)
            p.kill()
            p.wait(timeout=5.0)
        except Exception:
            pass


def test_cancel_cleanup_windows_flags_breakaway_and_error_fallbacks(tmp_path: Path, monkeypatch):
    import subprocess
    import job_runner

    logs_dir = tmp_path / "logs"
    cleanup_dir = tmp_path / "runner-cleanup"
    cleanup_dir.mkdir(parents=True)
    fake_sw_dir = tmp_path / "solidworks"
    fake_sw_dir.mkdir()
    (fake_sw_dir / "sw_kill.py").write_text("# stub\n", encoding="utf-8")

    monkeypatch.setattr(jobs, "git_sha", lambda *a, **kw: "deadbeef1234")
    monkeypatch.setattr(job_runner, "_SW_DIR", fake_sw_dir)
    monkeypatch.setenv("CAD_CANCEL_CLEANUP_WAIT_S", "0.25")

    popen_calls: list[tuple[list[str], dict[str, object]]] = []
    killed: list[str] = []

    class FakeSlowSwKill:
        pid = 42420
        returncode = None

        def wait(self, timeout=None):
            assert timeout == pytest.approx(0.25)
            raise subprocess.TimeoutExpired(cmd=["python", "sw_kill.py", "--dead"], timeout=timeout)

        def terminate(self):
            killed.append("terminate")

        def kill(self):
            killed.append("kill")

    def fake_popen_slow(cmd, **kw):
        popen_calls.append((list(cmd), dict(kw)))
        return FakeSlowSwKill()

    monkeypatch.setattr(job_runner.subprocess, "Popen", fake_popen_slow)
    job_runner._cleanup_orphaned_cad_after_force_kill(
        logs_dir, "20261208-061014-55e60e18", cleanup_log_dir=cleanup_dir, _is_nt=True
    )

    assert not killed
    assert len(popen_calls) == 1
    cmd0, kw0 = popen_calls[0]
    assert "-u" in cmd0 and "--dead" in cmd0 and "--skip-live-owners" in cmd0
    assert "--job-id" in cmd0 and "--logs-dir" in cmd0
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    new_pg = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    assert kw0["creationflags"] == (no_win | new_pg | breakaway)
    assert kw0["stdin"] is subprocess.DEVNULL
    assert kw0["close_fds"] is True

    events = [json.loads(ln) for ln in (logs_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events[-1]["still_running"] is True
    assert events[-1]["detached"] is True
    assert events[-1]["breakaway_requested"] is True
    assert events[-1]["job_breakaway"] is True
    assert events[-1]["cleanup_pid"] == 42420

    # Breakaway denial falls back to no_win | new_pg and reports breakaway_requested=False.
    popen_calls.clear()
    attempts = 0

    def fake_popen_no_breakaway(cmd, **kw):
        nonlocal attempts
        attempts += 1
        popen_calls.append((list(cmd), dict(kw)))
        if attempts == 1:
            raise PermissionError("breakaway disallowed by job object")
        return FakeSlowSwKill()

    monkeypatch.setattr(job_runner.subprocess, "Popen", fake_popen_no_breakaway)
    job_runner._cleanup_orphaned_cad_after_force_kill(
        logs_dir, "20261208-061014-55e60e18", cleanup_log_dir=cleanup_dir, _is_nt=True
    )
    assert len(popen_calls) == 2
    assert popen_calls[1][1]["creationflags"] == (no_win | new_pg)
    events = [json.loads(ln) for ln in (logs_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events[-1]["still_running"] is True
    assert events[-1]["detached"] is True
    assert events[-1]["breakaway_requested"] is False
    assert events[-1]["job_breakaway"] is False

    # Spawn failure emits cad_cancel_cleanup_error and cleans up its temp log.
    err_dir = tmp_path / "runner-cleanup-err"
    err_dir.mkdir()
    monkeypatch.setattr(job_runner.subprocess, "Popen", lambda *a, **kw: (_ for _ in ()).throw(OSError("spawn failed")))
    job_runner._cleanup_orphaned_cad_after_force_kill(
        logs_dir, "20261208-061014-55e60e18", cleanup_log_dir=err_dir, _is_nt=True
    )
    events = [json.loads(ln) for ln in (logs_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events[-1]["event"] == "cad_cancel_cleanup_error"
    assert "spawn failed" in events[-1]["error"]
    assert list(err_dir.iterdir()) == []

    # Missing/unwritable cleanup_log_dir or failed tempdir discovery falls back to DEVNULL cleanly.
    popen_calls.clear()

    class FakeFastSwKill:
        pid = 42421
        returncode = 0

        def wait(self, timeout=None):
            return 0

    def fake_popen_devnull(cmd, **kw):
        popen_calls.append((list(cmd), dict(kw)))
        return FakeFastSwKill()

    monkeypatch.setattr(job_runner.subprocess, "Popen", fake_popen_devnull)
    job_runner._cleanup_orphaned_cad_after_force_kill(
        logs_dir, "missing-log-dir", cleanup_log_dir=tmp_path / "does-not-exist", _is_nt=True
    )
    monkeypatch.setattr(
        job_runner.tempfile,
        "gettempdir",
        lambda: (_ for _ in ()).throw(FileNotFoundError("no usable temp dir")),
    )
    job_runner._cleanup_orphaned_cad_after_force_kill(logs_dir, "no-tempdir", _is_nt=True)
    assert len(popen_calls) == 2
    for _, kw in popen_calls:
        assert kw["stdout"] is subprocess.DEVNULL
        assert kw["stderr"] is subprocess.DEVNULL


def test_run_job_forced_cancel_invokes_cleanup_helper(tmp_path: Path, monkeypatch):
    import job_runner

    logs_dir = tmp_path / "logs"
    scratch_dir = tmp_path / "scratch"
    script = tmp_path / "slow.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

    monkeypatch.setenv("CAD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CAD_SCRATCH_DIR", str(scratch_dir))
    monkeypatch.setenv("CAD_ALLOWED_SCRIPT_ROOTS", str(tmp_path))
    monkeypatch.setenv("CAD_CANCEL_GRACE_S", "0.05")
    monkeypatch.setattr(jobs, "git_sha", lambda *a, **kw: "deadbeef1234")

    mf, _ = jobs.create_job(logs_dir, script=str(script), cwd=str(tmp_path), backend="local")
    jdir = jobs.job_dir(logs_dir, mf["job_id"])

    cleanup_calls: list[tuple[Path, str]] = []
    monkeypatch.setattr(
        job_runner,
        "_cleanup_orphaned_cad_after_force_kill",
        lambda ldir, jid: cleanup_calls.append((ldir, jid)),
    )

    orig_term = job_runner._terminate_child_gracefully

    def force_term(proc, grace_s):
        exited, _ = orig_term(proc, grace_s=0.01)
        return exited, True

    monkeypatch.setattr(job_runner, "_terminate_child_gracefully", force_term)

    def _trigger_cancel() -> None:
        deadline = time.time() + 5.0
        while time.time() < deadline:
            cur = jobs.read_job(logs_dir, mf["job_id"], reconcile_lost=False)
            if cur and cur.get("status") == "running" and cur.get("child_pid"):
                jobs.request_cancel(logs_dir, mf["job_id"], reason="test forced cancel")
                return
            time.sleep(0.02)

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    rc = job_runner.run_job(jdir, logs_dir, allowed_roots=[tmp_path])
    t.join(timeout=5.0)

    assert rc != 0
    assert cleanup_calls == [(logs_dir, mf["job_id"])]
    done = jobs.read_job(logs_dir, mf["job_id"], reconcile_lost=False)
    assert done["status"] == "cancelled"
