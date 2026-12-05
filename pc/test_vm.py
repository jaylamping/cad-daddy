"""Unit tests for pc/vm.py Parallels VM helper and hardened lease registry (no live VM needed)."""

import base64
from pathlib import Path
from types import SimpleNamespace

import pytest
import vm

SAMPLE_PRLCTL = """
ID: {f0d0853f-7122-487e-a851-5f89e9b4752b}
Name: Windows 11
State: stopped
OS: win-11
  cpu cpus=16 auto=off VT-x accl=high mode=64 type=arm
  memory size=61440Mb auto=off
  IP Addresses: 10.211.55.3, fe80::1
"""


def test_parse_vm_info():
    info = vm.parse_vm_info(SAMPLE_PRLCTL)
    assert info["id"] == "{f0d0853f-7122-487e-a851-5f89e9b4752b}"
    assert info["name"] == "Windows 11"
    assert info["state"] == "stopped"
    assert info["mem_mb"] == 61440
    assert info["cpus"] == 16
    assert info["ips"] == ["10.211.55.3", "fe80::1"]


def test_check_memory_fit_blocks_overcommit_and_notes_unknown_omlx():
    ok, msg = vm.check_memory_fit(60, 128.0, omlx_gb=82.1, host_reserve_gb=16.0)
    assert not ok
    assert "exceeds" in msg

    ok2, msg2 = vm.check_memory_fit(24, 128.0, omlx_gb=0.0, host_reserve_gb=16.0, omlx_known=False)
    assert ok2
    assert "unreachable" in msg2


def test_check_memory_fit_allows_sized_vm():
    ok, msg = vm.check_memory_fit(24, 128.0, omlx_gb=47.6, host_reserve_gb=16.0)
    assert ok
    assert "spare" in msg


def test_lease_lifecycle_tokens_generation_and_no_stale_revival(tmp_path: Path):
    d = tmp_path / "leases"
    t0 = 10_000.0
    l1 = vm.acquire_lease(
        d, "arm-fea", thread_id="thread-abc-123", harness="t3-code", model="gemini-4-neon",
        profile="fea", task="upper arm sweep", ttl_s=600, now=t0,
    )
    tok1 = l1["owner_token"]
    assert len(tok1) == 32
    assert l1["generation"] == 1
    assert l1["thread_id"] == "thread-abc-123"
    assert vm.lease_status_info(l1, now=t0 + 100)[0] == "active"

    # Durable lease file stores only SHA-256 hash, never plaintext owner_token
    raw_disk = (d / "arm-fea.json").read_text(encoding="utf-8")
    assert tok1 not in raw_disk
    assert "owner_token_sha256" in raw_disk

    # Another caller cannot overwrite an active lease without the owner token
    with pytest.raises(SystemExit, match="Refusing to overwrite active VM lease"):
        vm.acquire_lease(d, "arm-fea", thread_id="intruder", harness="other", now=t0 + 100)

    # Same owner token refreshes in place, preserving generation and started_at
    l1_same = vm.acquire_lease(
        d, "arm-fea", thread_id="thread-abc-123", harness="t3-code",
        owner_token=tok1, task="still working", ttl_s=600, now=t0 + 200,
    )
    assert l1_same["generation"] == 1
    assert l1_same["owner_token"] == tok1
    assert l1_same["started_at"] == t0

    # Beat requires matching token and generation
    with pytest.raises(SystemExit, match="owner token mismatch"):
        vm.beat_lease(d, "arm-fea", owner_token="wrong-token", now=t0 + 300)
    with pytest.raises(SystemExit, match="generation 99 is obsolete"):
        vm.beat_lease(d, "arm-fea", owner_token=tok1, expected_generation=99, now=t0 + 300)

    l1_b = vm.beat_lease(d, "arm-fea", owner_token=tok1, expected_generation=1, task="step 2 of 4", now=t0 + 500)
    assert l1_b["task"] == "step 2 of 4"
    assert vm.lease_status_info(l1_b, now=t0 + 900)[0] == "active"

    # Once expired, beat MUST NOT silently revive the stale lease
    with pytest.raises(SystemExit, match="Refusing to revive stale VM lease"):
        vm.beat_lease(d, "arm-fea", owner_token=tok1, now=t0 + 1200)

    # A new acquire over a stale lease increments generation and issues a new token
    l2 = vm.acquire_lease(d, "arm-fea", thread_id="thread-new", harness="t3-code", ttl_s=600, now=t0 + 1200)
    assert l2["generation"] == 2
    assert l2["owner_token"] != tok1

    # Old holder cannot release the new generation
    with pytest.raises(SystemExit, match="owner token mismatch"):
        vm.release_lease(d, "arm-fea", owner_token=tok1)

    # Stale prune removes expired leases and writes lease-history.jsonl
    pruned = vm.prune_leases(d, now=t0 + 2000)
    assert pruned == ["arm-fea"]
    assert vm.load_leases(d) == []
    assert (d / "lease-history.jsonl").is_file()


def test_lease_rejects_bad_names_and_dead_local_pid(tmp_path: Path):
    d = tmp_path / "leases"
    with pytest.raises(SystemExit):
        vm.acquire_lease(d, "../escape", thread_id="t1")
    with pytest.raises(SystemExit):
        vm.acquire_lease(d, "valid-id", thread_id="   ")

    lease = vm.acquire_lease(d, "dead-worker", thread_id="t2", pid=999999, now=1000.0)
    state, reason = vm.lease_status_info(lease, now=1010.0, this_host=lease["host"], pid_check=lambda p: False)
    assert state == "stale"
    assert "exited" in reason


def test_draining_blocks_acquire_beat_and_fences_drain_token(tmp_path: Path):
    d = tmp_path / "leases"
    lease = vm.acquire_lease(d, "active-holder", thread_id="t-1")
    drain = vm._set_drain(d, reason="stop")
    with pytest.raises(SystemExit, match="currently draining"):
        vm.acquire_lease(d, "late-agent", thread_id="t-late")
    with pytest.raises(SystemExit, match="currently draining"):
        vm.beat_lease(d, "active-holder", owner_token=lease["owner_token"])
    # Existing running jobs may still beat during drain when allow_during_drain=True
    vm.beat_lease(d, "active-holder", owner_token=lease["owner_token"], allow_during_drain=True)
    # Concurrent drain cannot overwrite active drain, and wrong drain_token cannot clear it
    with pytest.raises(SystemExit, match="already draining"):
        vm._set_drain(d, reason="second-stop")
    vm._clear_drain(d, drain_token="wrong-drain-token")
    assert vm.read_drain_state(d) is not None
    vm._clear_drain(d, drain_token=drain["drain_token"])
    assert vm.read_drain_state(d) is None


def test_exec_requires_active_lease_and_token(tmp_path: Path, monkeypatch):
    d = tmp_path / "leases"
    monkeypatch.delenv("CAD_VM_LEASE", raising=False)
    monkeypatch.delenv("CAD_VM_LEASE_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="without an active VM lease and owner token"):
        vm._require_and_beat_lease(d, None, None, allow_no_lease=False)

    lease = vm.acquire_lease(d, "my-run", thread_id="t-99", now=1000.0)
    with pytest.raises(SystemExit, match="without an active VM lease and owner token"):
        vm._require_and_beat_lease(d, "my-run", None, allow_no_lease=False)

    lid, tok = vm._require_and_beat_lease(d, "my-run", lease["owner_token"], allow_no_lease=False, now=1100.0)
    assert (lid, tok) == ("my-run", lease["owner_token"])
    reloaded = vm.load_leases(d)[0]
    assert reloaded["heartbeat_at"] == 1100.0


def test_stop_blocks_on_other_live_lease_and_names_thread_id(tmp_path: Path, monkeypatch):
    d = tmp_path / "leases"
    vm.acquire_lease(d, "other-agent", thread_id="31a04fd4-ba62", harness="t3-code", task="meshing hub")
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(d))
    monkeypatch.setenv("CAD_LOGS_DIR", str(tmp_path / "logs"))
    cfg = vm.load_config(include_user=False)
    args = SimpleNamespace(release_lease="my-own", token=None, suspend=False, force=False)
    with pytest.raises(SystemExit) as exc:
        vm.cmd_stop(cfg, "Windows 11", args)
    msg = str(exc.value)
    assert "31a04fd4-ba62" in msg
    assert "t3-code" in msg
    assert "meshing hub" in msg
    assert vm.read_drain_state(d) is None


def test_stop_rejects_wrong_token_for_release_lease(tmp_path: Path, monkeypatch):
    d = tmp_path / "leases"
    vm.acquire_lease(d, "only-me", thread_id="t-self", harness="t3-code")
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(d))
    monkeypatch.setenv("CAD_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.delenv("CAD_VM_LEASE_TOKEN", raising=False)
    cfg = vm.load_config(include_user=False)
    args = SimpleNamespace(release_lease="only-me", token="wrong", suspend=False, force=False)
    with pytest.raises(SystemExit, match="without its matching --token"):
        vm.cmd_stop(cfg, "Windows 11", args)
    assert len(vm.load_leases(d)) == 1
    assert vm.read_drain_state(d) is None


def test_stop_fails_closed_when_guest_probe_is_unknown_or_active(tmp_path: Path, monkeypatch):
    d = tmp_path / "leases"
    lease = vm.acquire_lease(d, "only-me", thread_id="t-self", harness="t3-code")
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(d))
    monkeypatch.setenv("CAD_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(vm, "vm_info", lambda name: {"state": "running", "name": name})
    cfg = vm.load_config(include_user=False)
    args = SimpleNamespace(release_lease="only-me", token=lease["owner_token"], suspend=False, force=False)

    monkeypatch.setattr(vm, "guest_solidworks_state", lambda name: ("unknown", "guest tools timed out"))
    with pytest.raises(SystemExit, match="could not verify guest SolidWorks state"):
        vm.cmd_stop(cfg, "Windows 11", args)
    # Drain marker MUST be cleared and own lease preserved when stop aborts
    assert vm.read_drain_state(d) is None
    assert len(vm.load_leases(d)) == 1

    monkeypatch.setattr(vm, "guest_solidworks_state", lambda name: ("active", "SLDWORKS:1234"))
    with pytest.raises(SystemExit, match="active SolidWorks/solver process"):
        vm.cmd_stop(cfg, "Windows 11", args)
    assert vm.read_drain_state(d) is None
    assert len(vm.load_leases(d)) == 1


def test_stop_allows_own_lease_release_when_no_other_blockers(tmp_path: Path, monkeypatch):
    d = tmp_path / "leases"
    lease = vm.acquire_lease(d, "only-me", thread_id="t-self", harness="t3-code")
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(d))
    monkeypatch.setenv("CAD_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(vm, "vm_info", lambda name: {"state": "stopped", "name": name})
    cfg = vm.load_config(include_user=False)
    args = SimpleNamespace(release_lease="only-me", token=lease["owner_token"], suspend=False, force=False)
    assert vm.cmd_stop(cfg, "Windows 11", args) == 0
    assert vm.load_leases(d) == []
    assert vm.read_drain_state(d) is None


def test_build_exec_command_never_uses_unsupported_cwd_flag():
    plain = vm.build_exec_command("/usr/local/bin/prlctl", "Windows 11", ["python", "foo.py"])
    assert "--cwd" not in plain
    assert plain[:4] == ["/usr/local/bin/prlctl", "exec", "Windows 11", "--current-user"]

    with_cwd = vm.build_exec_command("/usr/local/bin/prlctl", "Windows 11", ["python", "foo.py"], cwd=r"Z:\code\cad-daddy")
    assert "--cwd" not in with_cwd
    assert "-WindowStyle" in with_cwd and "Hidden" in with_cwd
    assert "-EncodedCommand" in with_cwd
    decoded = base64.b64decode(with_cwd[-1]).decode("utf-16le")
    assert "Set-Location -ErrorAction Stop 'Z:\\code\\cad-daddy'" in decoded
    assert "exit $LASTEXITCODE" in decoded

    ps_cwd = vm.build_exec_command(
        "/usr/local/bin/prlctl", "Windows 11",
        ["powershell.exe", "-NoProfile", "-Command", "python solidworks/selftest.py"],
        cwd=r"Z:\code\cad-daddy",
    )
    assert "--cwd" not in ps_cwd
    assert base64.b64decode(ps_cwd[-1]).decode("utf-16le") == "Set-Location -ErrorAction Stop 'Z:\\code\\cad-daddy'; python solidworks/selftest.py"


def test_start_refuses_running_vm_below_requested_profile_ram(tmp_path: Path, monkeypatch):
    d = tmp_path / "leases"
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(d))
    monkeypatch.setattr(vm, "vm_info", lambda name: {"state": "running", "mem_mb": 16 * 1024, "cpus": 8, "name": name})
    cfg = vm.load_config(include_user=False)
    args = SimpleNamespace(
        profile="fea", mem_gb=None, cpus=None, wait=False, wait_s=10.0, force=False,
        lease=None, token=None, thread_id="", harness="t3-code", model="", task="", ttl_s=None,
    )
    with pytest.raises(SystemExit, match="already running at 16 GiB RAM, which is below requested 32 GiB"):
        vm.cmd_start(cfg, "Windows 11", args)


def test_prlctl_retries_transient_exec_ipc_errors(monkeypatch):
    import subprocess

    sleeps: list[float] = []
    monkeypatch.setattr(vm, "_require_prlctl", lambda: "/usr/local/bin/prlctl")
    monkeypatch.setattr(vm.time, "sleep", lambda s: sleeps.append(s))

    # Retries both PrlJob_GetRetCode and PrlJob_GetResult on `prlctl exec` and succeeds on attempt 3
    outcomes = [
        subprocess.CompletedProcess(["prlctl"], 1, stdout="", stderr="PrlJob_GetRetCode: Invalid argument."),
        subprocess.CompletedProcess(["prlctl"], 1, stdout="", stderr="PrlJob_GetResult: Invalid argument."),
        subprocess.CompletedProcess(["prlctl"], 0, stdout="4242\n", stderr=""),
    ]
    calls = 0

    def fake_run(cmd, **kwargs):
        nonlocal calls
        calls += 1
        return outcomes.pop(0)

    monkeypatch.setattr(vm.subprocess, "run", fake_run)
    res = vm._prlctl("exec", "Windows 11", "--current-user", "cmd.exe", "/c", "echo ok", check=False)
    assert res.returncode == 0
    assert calls == 3
    assert sleeps == [0.5, 1.0]

    # Non-IPC failures (e.g., generic exit 2) are NOT retried
    sleeps.clear()
    calls = 0
    outcomes = [subprocess.CompletedProcess(["prlctl"], 2, stdout="", stderr="prlctl exit 2")]
    res2 = vm._prlctl("exec", "Windows 11", "--current-user", "cmd.exe", "/c", "bad", check=False)
    assert res2.returncode == 2
    assert calls == 1
    assert sleeps == []
