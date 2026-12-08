"""Tests for the rules sw_kill.py applies before it ends a SolidWorks instance (pytest). They need no SolidWorks."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sw_kill


def test_only_a_dead_instance_is_ended_without_force():
    """Guards: bug - an instance 28 minutes into a real solve was taken for hung and killed, leaving its solver running
    with nothing to read the result (holly-pc, 2026-11-11, PR #66); and half-closed instances that nobody was allowed to
    end stalled every launch until Joey ran taskkill by hand."""
    end = sw_kill.may_end
    assert end("zombie", False, False)[0] and end("orphan", False, False)[0]
    for healthy in ("idle", "solving", "busy", "unsettled", "gone"):
        assert not end(healthy, False, False)[0]
        assert end(healthy, False, True)[0]
    assert not end("zombie", True, False)[0]  # the keeper is replaced by launch(), not by a passing session
    assert end("idle", True, True)[0]


def test_a_dead_looking_instance_is_watched_before_it_is_ended():
    """Guards: bug - a process in its first second, or in an ordinary exit, has no windows and answers nothing, exactly
    like a half-closed one, and an instance driven by a client this module has no record of reads as abandoned while it
    meshes (found reviewing sw_kill.py on holly-pc, 2026-11-13). launch() watches 20 s and 300 s before it believes
    either; ending on one look would end another session's launch or its working instance."""
    assert sw_kill.settled("zombie", 1) == "unsettled" and sw_kill.settled("orphan", 20) == "unsettled"
    assert sw_kill.settled("zombie", 400) == "zombie"

    def nap(_s):
        return None

    looks = iter(["zombie", "zombie", "gone"])  # an ordinary exit finishing
    assert not sw_kill.stays_dead(lambda: next(looks), 20, sleep=nap)
    looks = iter(["orphan"] * 10 + ["busy"] + ["orphan"] * 60)  # a mesh that answered once
    assert not sw_kill.stays_dead(lambda: next(looks), 300, sleep=nap)
    assert sw_kill.stays_dead(lambda: "zombie", 20, sleep=nap)
    assert sw_kill.stays_dead(lambda: "zombie", 20, sleep=nap, expected="zombie")
    # Zombie (20 s watch) must never accept an orphan transition, which requires 300 s.
    assert not sw_kill.stays_dead(lambda: "orphan", 20, sleep=nap, expected="zombie")
    # An orphan (300 s watch) that half-closes into a zombie stays dead and is still ended.
    degrading = iter(["orphan", "orphan", "zombie", "zombie", "zombie"])
    assert sw_kill.stays_dead(lambda: next(degrading, "zombie"), 20, sleep=nap, expected="orphan")
    assert not sw_kill.stays_dead(lambda: "idle", 20, sleep=nap)
    # A mesh for an unrecorded client never answers (19 minutes seen), but it burns a core; a half-closed one does too.
    assert sw_kill.working("orphan", 290, 300) and not sw_kill.working("orphan", 3, 300)
    assert not sw_kill.working("zombie", 290, 300)


def _install_fake_sw_env(monkeypatch, tmp_path: Path, *, rows, owner_alive=False, solving=False, kill_return=None, started_after=None):
    """Install lightweight fake sw_instance & psutil modules so sw_kill.main() can be tested on any OS."""
    claims_dir = tmp_path / "claims"
    claims_dir.mkdir(parents=True, exist_ok=True)
    dropped: list[int] = []
    kill_calls: list[tuple[int, float]] = []
    started_map = {r[0]: 1000.0 + r[0] for r in rows}
    after_map = dict(started_map if started_after is None else started_after)

    fake_claims = types.SimpleNamespace(claims_dir=lambda: claims_dir)
    fake_sw = types.ModuleType("sw_instance")
    fake_sw.keeper_pid = lambda: -1
    fake_sw.status = lambda: list(rows)
    fake_sw.state = lambda row: "zombie" if row[3] == 0 else "orphan"
    fake_sw.who = lambda pid: f"client-{pid}"
    fake_sw._claims = lambda: fake_claims
    fake_sw._owner_alive = lambda pid: owner_alive(pid) if callable(owner_alive) else bool(owner_alive)
    fake_sw._solving = lambda pid: solving(pid) if callable(solving) else bool(solving)

    def _started(pid):
        return after_map.get(pid) if kill_calls else started_map.get(pid)

    def _kill_tree(pid, started):
        kill_calls.append((pid, started))
        return list(kill_return) if kill_return is not None else [pid]

    fake_sw._started = _started
    fake_sw.kill_tree = _kill_tree
    fake_sw._drop_owner = lambda pid: dropped.append(pid)

    monkeypatch.setattr(sw_kill.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "sw_instance", fake_sw)
    monkeypatch.setattr(sw_kill, "_helpers_without_solidworks", lambda keeper=None: [])
    monkeypatch.setattr(sw_kill, "_cpu_s", lambda pid: 0.0)
    return claims_dir, dropped, kill_calls


def test_skip_live_owners_protects_unrelated_live_instance_even_with_zero_windows(tmp_path: Path, monkeypatch):
    rows = [(5001, 120, 10, 0, 500, False)]  # windows == 0 -> classify() reports zombie
    claims_dir, dropped, kill_calls = _install_fake_sw_env(
        monkeypatch, tmp_path, rows=rows, owner_alive=True, solving=True
    )
    monkeypatch.setattr(sw_kill, "stays_dead", lambda *a, **kw: True)

    rc = sw_kill.main(["--dead", "--skip-live-owners"])
    assert rc == 0
    assert kill_calls == []
    assert dropped == []
    assert not (claims_dir / "kills.log").exists()


def test_empty_kill_tree_skips_drop_owner_and_false_kill_log(tmp_path: Path, monkeypatch):
    # Case 1: concurrent sweep already ended PID 5002 (kill_tree returns [] and _started changed)
    rows = [(5002, 120, 10, 0, 500, False)]
    claims_dir, dropped, kill_calls = _install_fake_sw_env(
        monkeypatch,
        tmp_path,
        rows=rows,
        owner_alive=False,
        kill_return=[],
        started_after={5002: 9999.0},
    )
    seen_expected: list[str | None] = []

    def fake_stays_dead(look, watch_s, poll_s=5.0, sleep=None, expected=None):
        seen_expected.append(expected)
        return True

    monkeypatch.setattr(sw_kill, "stays_dead", fake_stays_dead)
    rc = sw_kill.main(["--dead"])
    assert rc == 0
    assert seen_expected == ["zombie"]
    assert len(kill_calls) == 1
    assert dropped == []
    assert not (claims_dir / "kills.log").exists()

    # Case 2: target survived kill_tree (kill_tree returns [] and _started unchanged) -> rc=1, no _drop_owner
    claims_dir2, dropped2, kill_calls2 = _install_fake_sw_env(
        monkeypatch,
        tmp_path / "case2",
        rows=rows,
        owner_alive=False,
        kill_return=[],
        started_after={5002: 6002.0},
    )
    (tmp_path / "case2").mkdir(exist_ok=True)
    rc2 = sw_kill.main(["--dead"])
    assert rc2 == 1
    assert len(kill_calls2) == 1
    assert dropped2 == []
    assert not (claims_dir2 / "kills.log").exists()


def test_dead_sweep_lock_serializes_concurrent_sweeps_and_emits_finished_event(tmp_path: Path, monkeypatch):
    import os
    import psutil

    rows = [(5003, 120, 10, 0, 500, False)]
    logs_dir = tmp_path / "logs"
    claims_dir, dropped, kill_calls = _install_fake_sw_env(
        monkeypatch, tmp_path, rows=rows, owner_alive=False, kill_return=[5003]
    )
    monkeypatch.setattr(sw_kill, "stays_dead", lambda *a, **kw: True)

    # Pre-seed an active lock held by our own live process -> second --dead sweep exits 0 without killing
    own_created = repr(psutil.Process(os.getpid()).create_time())
    (claims_dir / "sw_kill_dead.lock").write_text(f"{os.getpid()} {own_created}\n", encoding="utf-8")

    rc_locked = sw_kill.main(["--dead", "--job-id", "job-locked", "--logs-dir", str(logs_dir)])
    assert rc_locked == 0
    assert kill_calls == []

    # Remove lock -> sweep runs, ends PID 5003, drops owner, releases lock, and emits completion event
    (claims_dir / "sw_kill_dead.lock").unlink()
    rc_ok = sw_kill.main(["--dead", "--skip-live-owners", "--job-id", "job-done", "--logs-dir", str(logs_dir)])
    assert rc_ok == 0
    assert len(kill_calls) == 1
    assert dropped == [5003]
    assert not (claims_dir / "sw_kill_dead.lock").exists()

    events = [json.loads(ln) for ln in (logs_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(events) == 2
    assert events[0]["event"] == "cad_cancel_cleanup_finished"
    assert events[0]["job_id"] == "job-locked"
    assert events[0]["skipped_locked"] is True
    assert events[1]["event"] == "cad_cancel_cleanup_finished"
    assert events[1]["job_id"] == "job-done"
    assert events[1]["ended_pids"] == [5003]
    assert events[1]["skipped_locked"] is False


def test_dead_sweep_lock_preserves_fresh_empty_lock_rescan_and_exception_rc(tmp_path: Path, monkeypatch):
    import psutil

    # 1. Fresh empty lock file (creator hasn't written token yet) MUST NOT be stolen as stale.
    fresh_claims = tmp_path / "fresh_claims"
    fresh_claims.mkdir()
    (fresh_claims / "sw_kill_dead.lock").write_text("", encoding="utf-8")
    with sw_kill._dead_sweep_lock(fresh_claims, psutil, empty_grace_s=5.0) as (got_lock, _):
        assert got_lock is False

    # 2. Overlapping cancel of Job B during Sweep A writes sw_kill_dead.rescan; Sweep A rescans and ends B.
    b_alive = [True]
    rows_state = [[(6001, 120, 10, 0, 500, False), (6002, 120, 10, 0, 500, False)]]
    claims_dir, dropped, kill_calls = _install_fake_sw_env(
        monkeypatch,
        tmp_path / "overlap",
        rows=rows_state[0],
        owner_alive=lambda pid: b_alive[0] if pid == 6002 else False,
    )
    fake_sw = sys.modules["sw_instance"]
    fake_sw.status = lambda: list(rows_state[0])

    def _kill_and_overlap(pid, started):
        kill_calls.append((pid, started))
        rows_state[0] = [r for r in rows_state[0] if r[0] != pid]
        if pid == 6001:
            # Simulate Job B being force-cancelled while Sweep A holds the lock -> Sweep B queues rescan.
            b_alive[0] = False
            assert sw_kill.main(["--dead", "--skip-live-owners"]) == 0
            assert (claims_dir / "sw_kill_dead.rescan").is_file()
        return [pid]

    fake_sw.kill_tree = _kill_and_overlap
    monkeypatch.setattr(sw_kill, "stays_dead", lambda *a, **kw: True)
    assert sw_kill.main(["--dead", "--skip-live-owners"]) == 0
    assert [p for p, _ in kill_calls] == [6001, 6002]
    assert dropped == [6001, 6002]
    assert not (claims_dir / "sw_kill_dead.rescan").exists()

    # 3. Uncaught exception during sweep emits rc=1 (never rc=0) in cad_cancel_cleanup_finished.
    logs_dir = tmp_path / "err_logs"
    _install_fake_sw_env(monkeypatch, tmp_path / "err", rows=[])
    sys.modules["sw_instance"].status = lambda: (_ for _ in ()).throw(OSError("status boom"))
    with pytest.raises(OSError, match="status boom"):
        sw_kill.main(["--dead", "--job-id", "job-boom", "--logs-dir", str(logs_dir)])
    ev = json.loads((logs_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert ev["event"] == "cad_cancel_cleanup_finished"
    assert ev["job_id"] == "job-boom"
    assert ev["rc"] == 1
