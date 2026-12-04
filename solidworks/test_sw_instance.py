"""Tests for the parts of sw_instance that need no SolidWorks (pytest). Windows only: the module imports pywin32."""

import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("win32gui", reason="sw_instance is Windows only")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sw_instance


def test_only_a_half_closed_or_undriven_instance_is_unhealthy():
    """Guards: bug - launch() refused for 300 s behind any instance that was solving or meshing, so sessions took turns
    (holly-pc, 2026-11-12, PR #70); and one half-closed instance stalled every launch at the splash screen (PR #66)."""
    c = sw_instance.classify
    assert c(True, 93, False, False) == "idle"
    assert c(False, 93, True, False) == "solving"  # star.exe under it, client blocked or gone
    assert c(False, 93, False, True) == "busy"  # meshing or rebuilding: no solver, client alive in the call
    assert c(False, 93, False, False) == "orphan"  # client killed mid-call
    # Half-closed wins over everything: its killed-off solver and a client hung in ExitApp must not make it look healthy.
    assert c(False, 0, True, True) == "zombie"


def test_startup_limit_stops_while_a_healthy_instance_is_busy_and_a_zombie_ends_it(monkeypatch):
    """Guards: bug - a start waits at the splash screen until the oldest instance answers (150 s and more, holly-pc,
    2026-11-13, PR #70), so a fixed 300 s startup limit would refuse behind a long solve just as the old guard did."""
    now = [1000.0]
    others = [[(7, "solving")]]
    monkeypatch.setattr(sw_instance.time, "time", lambda: now[0])
    monkeypatch.setattr(sw_instance.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(sw_instance, "_others", lambda own_pid=None: others[0])
    clock = sw_instance._StartClock(1, timeout=300, busy_wait=7200)
    now[0] += 3000  # a 50 minute solve in the instance the splash screen waits for
    assert clock.running()
    others[0] = []
    now[0] += 200  # it answered: the ordinary limit runs again
    assert clock.running()
    now[0] += 200
    assert not clock.running()

    clock = sw_instance._StartClock(1, timeout=300, busy_wait=7200)
    others[0] = [(7, "busy")]
    now[0] += 7600  # busy_wait is the cap
    assert not clock.running()

    clock = sw_instance._StartClock(1, timeout=300, busy_wait=7200)
    others[0] = [(8, "zombie")]
    now[0] += 20
    with pytest.raises(RuntimeError, match="half-closed"):
        clock.running()

    # An instance in an ordinary exit looks half-closed for a few seconds. It must not end the launch.
    clock = sw_instance._StartClock(1, timeout=300, busy_wait=7200)
    looks = iter([[(9, "zombie")], [(9, "zombie")], []])
    monkeypatch.setattr(sw_instance, "_others", lambda own_pid=None: next(looks, []))
    now[0] += 20
    assert clock.running()


def test_big_solve_takes_only_a_lock_whose_holder_has_gone(tmp_path):
    """Guards: bug - a 13 GB solve started beside another session's run and stopped it (holly-pc, 2026-11-13, PR #70).
    The lock only helps if a live holder is never displaced, including one that wrote the file by hand."""
    lock = tmp_path / "solve.lock"
    lock.write_text("gone thread\n999999999\n1.0\n")  # no such process
    with sw_instance.big_solve("a", path=str(lock), timeout=5, poll=0.1):
        text = lock.read_text()
        assert text.splitlines()[:2] == ["a", str(os.getpid())]
        # This process holds it and is alive, so a second taker waits and then gives up; the lock is left alone.
        with pytest.raises(TimeoutError), sw_instance.big_solve("b", path=str(lock), timeout=0.3, poll=0.1):
            pass
        assert lock.read_text() == text
    assert not lock.exists()

    for by_hand in (f"left arm thread, pid {os.getpid()}, started 2026-11-13T09:30", "left arm thread, back soon"):
        lock.write_text(by_hand)  # another layout: held unless every pid in it is gone
        with pytest.raises(TimeoutError), sw_instance.big_solve("b", path=str(lock), timeout=0.3, poll=0.1):
            pass
        assert lock.read_text() == by_hand
    lock.write_text("left arm thread, pid 999999999")
    with sw_instance.big_solve("b", path=str(lock), timeout=5, poll=0.1):
        pass


def test_the_keeper_is_started_only_where_switched_on_and_replaced_when_it_hangs_or_grows():
    """Guards: bug - launches sat at the splash screen for up to 19 minutes behind the oldest instance's result
    read-back; with an idle keeper as the oldest, 22 launches passed in about 2 s (holly-pc, 2026-11-13). The keeper has
    no client, so a hung or bloated one would otherwise stall or refuse every launch for good."""
    due = sw_instance.keeper_due
    assert due(False, None, None, None) == "none"  # Joey-PC: no switch file, no keeper
    assert due(True, None, None, None) == "start"  # after a reboot, the first launch brings it back
    assert due(True, 4242, True, 270) == "none"
    assert due(True, 4242, False, 270) == "restart"
    assert due(True, 4242, True, sw_instance.KEEPER_MAX_MB + 1) == "restart"


def test_a_launch_is_refused_when_the_temp_folder_is_unset_or_missing(tmp_path):
    """Guards: bug - a launch from a process with TEMP unset stopped at a hidden "Environment variable 'temp' must be
    set" box and waited out its whole timeout (holly-pc, 2026-11-14)."""
    good = str(tmp_path)
    assert sw_instance.temp_problem({"TEMP": good, "TMP": good}) is None
    assert "TEMP is not set" in sw_instance.temp_problem({"TMP": good})
    assert "TMP is not set" in sw_instance.temp_problem({"TEMP": good, "TMP": ""})
    assert "does not exist" in sw_instance.temp_problem({"TEMP": good, "TMP": str(tmp_path / "gone")})


def test_settle_welcome_waits_after_ready_even_when_cold_launch_exceeded_wait_s(monkeypatch):
    """Guards: bug - on a 19 s cold boot in joey-vm (2026-12-04), wait_s - (now - create_time) was <= 0 by the time
    launch() returned, so settle_welcome() exited immediately and swWelcomeScreen popped up during LoadFile4."""
    now = [1019.0]  # 19 s after create_time=1000.0
    welcome_at = 1020.0  # Welcome screen arrives 1 s after launch() returned
    closed_calls = [0]

    monkeypatch.setattr(sw_instance.time, "time", lambda: now[0])
    monkeypatch.setattr(sw_instance.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(sw_instance, "_READY_AT", {4242: 1019.0})
    monkeypatch.setattr(sw_instance, "_WELCOME_CLOSED", set())
    monkeypatch.setattr(sw_instance, "_has_welcome", lambda pid: False)

    def fake_close(pid):
        if now[0] >= welcome_at:
            closed_calls[0] += 1
            sw_instance._WELCOME_CLOSED.add(pid)
            return 1
        return 0

    monkeypatch.setattr(sw_instance, "close_welcome", fake_close)
    assert sw_instance.settle_welcome(4242, young_s=60, wait_s=15) == 1
    assert closed_calls[0] == 1
    assert 4242 in sw_instance._WELCOME_CLOSED


def test_settle_welcome_raises_when_welcome_screen_refuses_to_close(monkeypatch):
    """Guards: bug - settle_welcome() returned cleanly even if swWelcomeScreen remained open after 10 s, letting
    import_step() hang inside LoadFile4."""
    now = [2000.0]
    monkeypatch.setattr(sw_instance.time, "time", lambda: now[0])
    monkeypatch.setattr(sw_instance.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(sw_instance, "_READY_AT", {5150: 2000.0})
    monkeypatch.setattr(sw_instance, "_WELCOME_CLOSED", set())
    monkeypatch.setattr(sw_instance, "_has_welcome", lambda pid: True)

    def fake_close(pid):
        sw_instance._WELCOME_CLOSED.add(pid)
        return 1

    monkeypatch.setattr(sw_instance, "close_welcome", fake_close)
    with pytest.raises(RuntimeError, match="Welcome screen did not close"):
        sw_instance.settle_welcome(5150, young_s=60, wait_s=15)
    assert 5150 not in sw_instance._WELCOME_CLOSED


def test_big_solve_creates_missing_parent_directory(tmp_path):
    lock = tmp_path / "nested" / "dir" / "solve.lock"
    with sw_instance.big_solve("nested-job", path=str(lock), timeout=5, poll=0.1):
        assert lock.is_file()
    assert not lock.exists()


def test_solve_lock_refuses_stale_takeover_while_solver_process_is_alive(tmp_path, monkeypatch):
    lock = tmp_path / "solve.lock"
    lock.write_text("dead-python\n999999999\n1.0\n")
    monkeypatch.setattr(sw_instance, "_active_solver_pids", lambda: ["cwanalysisproc.exe:4242"])
    holder = sw_instance._solve_lock_holder(str(lock))
    assert holder is not None and "cwanalysisproc.exe:4242" in holder


