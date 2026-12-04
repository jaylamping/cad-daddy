"""Unit tests for pc/vm.py Parallels VM helper and mandatory lease registry (no live VM needed)."""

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


def test_check_memory_fit_blocks_overcommit():
    ok, msg = vm.check_memory_fit(60, 128.0, omlx_gb=82.1, host_reserve_gb=16.0)
    assert not ok
    assert "exceeds" in msg


def test_check_memory_fit_allows_sized_vm():
    ok, msg = vm.check_memory_fit(24, 128.0, omlx_gb=47.6, host_reserve_gb=16.0)
    assert ok
    assert "spare" in msg


def test_lease_lifecycle_expiry_and_prune(tmp_path: Path):
    d = tmp_path / "leases"
    t0 = 10_000.0
    l1 = vm.acquire_lease(
        d, "arm-fea", thread_id="thread-abc-123", harness="t3-code", model="gemini-4-neon",
        profile="fea", task="upper arm sweep", ttl_s=600, now=t0,
    )
    assert l1["thread_id"] == "thread-abc-123"
    assert vm.lease_status_info(l1, now=t0 + 100)[0] == "active"

    # Beat refreshes heartbeat and updates task
    l1_b = vm.beat_lease(d, "arm-fea", task="step 2 of 4", now=t0 + 500)
    assert l1_b["task"] == "step 2 of 4"
    assert vm.lease_status_info(l1_b, now=t0 + 900)[0] == "active"

    # After TTL expires, lease becomes stale and prune removes it
    assert vm.lease_status_info(l1_b, now=t0 + 1200)[0] == "stale"
    pruned = vm.prune_leases(d, now=t0 + 1200)
    assert pruned == ["arm-fea"]
    assert vm.load_leases(d) == []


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


def test_exec_requires_active_lease_and_refreshes_heartbeat(tmp_path: Path, monkeypatch):
    d = tmp_path / "leases"
    monkeypatch.delenv("CAD_VM_LEASE", raising=False)
    with pytest.raises(SystemExit, match="without an active VM lease"):
        vm._require_and_beat_lease(d, None, allow_no_lease=False)

    vm.acquire_lease(d, "my-run", thread_id="t-99", now=1000.0)
    lid = vm._require_and_beat_lease(d, "my-run", allow_no_lease=False)
    assert lid == "my-run"
    reloaded = vm.load_leases(d)[0]
    assert reloaded["heartbeat_at"] > 1000.0


def test_stop_blocks_on_other_live_lease_and_names_thread_id(tmp_path: Path, monkeypatch):
    d = tmp_path / "leases"
    vm.acquire_lease(d, "other-agent", thread_id="31a04fd4-ba62", harness="t3-code", task="meshing hub")
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(d))
    cfg = vm.load_config()
    args = SimpleNamespace(release_lease="my-own", suspend=False, force=False)
    with pytest.raises(SystemExit) as exc:
        vm.cmd_stop(cfg, "Windows 11", args)
    msg = str(exc.value)
    assert "31a04fd4-ba62" in msg
    assert "t3-code" in msg
    assert "meshing hub" in msg


def test_stop_allows_own_lease_release_when_no_other_blockers(tmp_path: Path, monkeypatch):
    d = tmp_path / "leases"
    vm.acquire_lease(d, "only-me", thread_id="t-self", harness="t3-code")
    monkeypatch.setenv("CAD_VM_LEASES_DIR", str(d))
    monkeypatch.setattr(vm, "vm_info", lambda name: {"state": "stopped", "name": name})
    cfg = vm.load_config()
    args = SimpleNamespace(release_lease="only-me", suspend=False, force=False)
    assert vm.cmd_stop(cfg, "Windows 11", args) == 0
    assert vm.load_leases(d) == []
