"""Cross-platform unit tests for stall_watch progress detection in solidworks/sw_instance.py.

Loads solidworks/sw_instance.py with isolated stub modules when pywin32 is absent
so tests run on macOS, Ubuntu CI, and Windows CI without polluting sys.modules or sys.path.
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import pytest

SW_INSTANCE_PATH = Path(__file__).resolve().parent / "sw_instance.py"


@pytest.fixture()
def sw_instance_mod(monkeypatch: pytest.MonkeyPatch):
    """Load solidworks/sw_instance.py in an isolated module object without touching live COM."""
    monkeypatch.setattr(sys, "path", list(sys.path))

    fake_cfg = types.ModuleType("config")
    fake_cfg.heavy_lock_from_config = lambda: Path(tempfile.gettempdir()) / "sw_test_solve.lock"
    monkeypatch.setitem(sys.modules, "config", fake_cfg)

    if sys.platform != "win32":
        for name in ("ctypes.wintypes", "msvcrt"):
            if importlib.util.find_spec(name) is None:
                monkeypatch.setitem(sys.modules, name, types.ModuleType(name))

    win32com_mod = types.ModuleType("win32com")
    win32com_client = types.ModuleType("win32com.client")
    win32com_mod.client = win32com_client
    for name, mod in (
        ("pythoncom", types.ModuleType("pythoncom")),
        ("win32com", win32com_mod),
        ("win32com.client", win32com_client),
        ("win32con", types.ModuleType("win32con")),
        ("win32gui", types.ModuleType("win32gui")),
        ("win32process", types.ModuleType("win32process")),
    ):
        monkeypatch.setitem(sys.modules, name, mod)

    spec = importlib.util.spec_from_file_location("_sw_instance_stall_under_test", SW_INSTANCE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _StepStop:
    """Deterministic stop event that advances a fake monotonic clock on each wait() up to max_polls."""

    def __init__(self, mono_clock: list[float], max_polls: int, on_poll=None):
        self.mono_clock = mono_clock
        self.max_polls = max_polls
        self.on_poll = on_poll
        self.polls = 0
        self._stopped = False

    def is_set(self) -> bool:
        return self._stopped

    def set(self) -> None:
        self._stopped = True

    def wait(self, timeout: float) -> bool:
        if self._stopped or self.polls >= self.max_polls:
            return True
        self.mono_clock[0] += timeout
        self.polls += 1
        if self.on_poll is not None:
            self.on_poll(self.polls)
        return self._stopped


def _make_watch(sw_instance_mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stall_s=180.0, poll=5.0):
    wall_clock = [1_700_000_000.0]
    mono_clock = [1000.0]
    cpu_proc = [10.0]
    reports: list[float] = []

    monkeypatch.setattr(sw_instance_mod.time, "time", lambda: wall_clock[0])
    monkeypatch.setattr(sw_instance_mod.time, "monotonic", lambda: mono_clock[0])
    monkeypatch.setattr(sw_instance_mod.time, "process_time", lambda: cpu_proc[0])
    monkeypatch.setattr(sw_instance_mod.time, "thread_time", lambda: 0.0)

    watch = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=stall_s, poll=poll)
    watch.tid = threading.get_ident()
    monkeypatch.setattr(watch, "_waiting_on_purpose", lambda: False)
    monkeypatch.setattr(watch, "_working", lambda: False)
    monkeypatch.setattr(watch, "_report", lambda idle: reports.append(idle))
    return watch, mono_clock, wall_clock, cpu_proc, reports


def _wait_until_settled_in(watch, expected_fn: str, timeout: float = 5.0) -> tuple:
    """Wait until the watched thread's real stack is blocked in wait() under expected_fn and stable across two reads."""
    deadline = time.monotonic() + timeout
    prev = None
    while time.monotonic() < deadline:
        frame = sys._current_frames().get(watch.tid)
        names = []
        f = frame
        while f is not None:
            names.append(f.f_code.co_name)
            f = f.f_back
        if expected_fn in names and "wait" in names:
            sig = watch._stack_sig()
            if sig is not None and sig == prev:
                return sig
            prev = sig
        time.sleep(0.005)
    raise AssertionError(f"thread {watch.tid} did not settle inside {expected_fn!r}")


def test_com_bound_script_advancing_across_calls_does_not_false_stall(sw_instance_mod, tmp_path, monkeypatch):
    """Guards: bug - COM-bound build scripts (job 20261211-092448-8a262540) use <2% Python CPU per poll
    while steadily completing SolidWorks features, causing a false 181 s STALLED report."""
    watch, mono, _wall, cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=180.0, poll=5.0)
    current_sig = [("frame-0", "build_forearm_p1.py", 100)]

    def on_poll(poll_idx: int):
        # Tiny Python CPU (<0.2% of 5 s poll), well below the 2% threshold, but moving between COM calls.
        cpu_proc[0] += 0.005
        if poll_idx % 2 == 0:
            current_sig[0] = (f"frame-{poll_idx}", "build_forearm_p1.py", 100 + poll_idx)

    monkeypatch.setattr(watch, "_stack_sig", lambda: current_sig[0])
    watch._stop = _StepStop(mono, max_polls=60, on_poll=on_poll)  # 300 s of active COM work
    watch._run()
    assert reports == []


def test_low_cpu_loop_with_aliased_frame_id_does_not_false_stall_and_rearms(sw_instance_mod, tmp_path, monkeypatch):
    """Even when CPython reuses the exact same wrapper frame ID across calls and process CPU stays <2% per poll,
    cumulative watched-thread CPU progress prevents false stalls and rearms after a genuine stall."""
    watch, mono, _wall, cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    aliased_sig = ((101, 201, "swk.py", 350, 42),)
    thread_cpu = [1.0]

    def on_poll(poll_idx: int):
        # Polls 1..6: active low-CPU loop (3 ms/poll = 0.06% CPU) with identical aliased stack signature -> no stall.
        # Polls 7..12: genuine hang (0 ms thread CPU, identical signature) -> 1st stall at poll 11 (20 s idle).
        # Poll 13: hung call returns and runs 10 ms on watched thread, re-entering same aliased signature -> rearms.
        # Polls 14..18: second genuine hang (0 ms thread CPU) -> 2nd stall at poll 17 (20 s idle).
        if poll_idx <= 6:
            cpu_proc[0] += 0.003
            thread_cpu[0] += 0.003
        elif poll_idx == 13:
            cpu_proc[0] += 0.010
            thread_cpu[0] += 0.010

    monkeypatch.setattr(watch, "_stack_sig", lambda: aliased_sig)
    monkeypatch.setattr(watch, "_watched_thread_cpu", lambda: thread_cpu[0])
    watch._stop = _StepStop(mono, max_polls=18, on_poll=on_poll)
    watch._run()
    assert len(reports) == 2


def test_stuck_com_call_with_frozen_stack_reports_stall_once(sw_instance_mod, tmp_path, monkeypatch):
    """A genuine COM hang keeps the same call stack and ~0% CPU for >= stall_s and reports once."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=180.0, poll=5.0)
    frozen = ((101, 201, "swk.py", 350, 42),)
    monkeypatch.setattr(watch, "_stack_sig", lambda: frozen)
    monkeypatch.setattr(watch, "_watched_thread_cpu", lambda: 2.5)
    watch._stop = _StepStop(mono, max_polls=50)  # 250 s frozen
    watch._run()
    assert len(reports) == 1
    assert reports[0] >= 180.0


def test_wall_clock_jump_does_not_affect_stall_detection(sw_instance_mod, tmp_path, monkeypatch):
    """Elapsed/idle tracking uses time.monotonic(), so backward wall-clock jumps never mask a real stall."""
    watch, mono, wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    frozen = ((101, 201, "swk.py", 350, 42),)

    def on_poll(poll_idx: int):
        if poll_idx == 2:
            wall[0] -= 3600.0  # NTP/DST backward wall-clock jump

    monkeypatch.setattr(watch, "_stack_sig", lambda: frozen)
    watch._stop = _StepStop(mono, max_polls=6, on_poll=on_poll)
    watch._run()
    assert len(reports) == 1
    assert reports[0] == pytest.approx(20.0)


def test_recovery_after_stall_rearms_watch_for_subsequent_stall(sw_instance_mod, tmp_path, monkeypatch):
    """After a hung call returns (stack changes), a later genuine stall is reported again."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    sig = [(1, 10, "a.py", 10, 2)]

    def on_poll(poll_idx: int):
        if poll_idx == 6:
            sig[0] = (2, 20, "b.py", 30, 8)  # recovered and moved to a new call

    monkeypatch.setattr(watch, "_stack_sig", lambda: sig[0])
    watch._stop = _StepStop(mono, max_polls=12, on_poll=on_poll)
    watch._run()
    assert len(reports) == 2


def test_stack_movement_during_working_check_suppresses_report(sw_instance_mod, tmp_path, monkeypatch):
    """If the COM call finishes during the 1 s _working() CPU sample, no false stall report is emitted."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    sig = [(1, 10, "swk.py", 350, 12)]

    def fake_working() -> bool:
        mono[0] += 1.0
        sig[0] = (2, 10, "swk.py", 360, 24)  # call returned during the 1 s sample
        return False

    monkeypatch.setattr(watch, "_stack_sig", lambda: sig[0])
    monkeypatch.setattr(watch, "_working", fake_working)
    watch._stop = _StepStop(mono, max_polls=6)
    watch._run()
    assert reports == []


def test_cpu_progress_during_working_check_suppresses_report(sw_instance_mod, tmp_path, monkeypatch):
    """Python CPU progress during the 1 s _working() sample suppresses reporting even if the stack aliases."""
    watch, mono, _wall, cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    aliased_sig = ((1, 10, "swk.py", 350, 12),)

    def fake_working() -> bool:
        mono[0] += 1.0
        cpu_proc[0] += 0.5  # script ran 0.5 s of Python CPU during _working() and re-entered the same call site
        return False

    monkeypatch.setattr(watch, "_stack_sig", lambda: aliased_sig)
    monkeypatch.setattr(watch, "_working", fake_working)
    watch._stop = _StepStop(mono, max_polls=6)
    watch._run()
    assert reports == []


def test_thread_cpu_progress_during_working_check_suppresses_report(sw_instance_mod, tmp_path, monkeypatch):
    """Watched-thread CPU progress during _working() suppresses reporting even under 2% process CPU and aliased stack."""
    watch, mono, _wall, cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    aliased_sig = ((1, 10, "swk.py", 350, 12),)
    tcpu = [3.0]

    def fake_working() -> bool:
        mono[0] += 1.0
        cpu_proc[0] += 0.01  # <2% of 1 s sample
        tcpu[0] += 0.01  # >5 ms watched-thread CPU progress
        return False

    monkeypatch.setattr(watch, "_stack_sig", lambda: aliased_sig)
    monkeypatch.setattr(watch, "_watched_thread_cpu", lambda: tcpu[0])
    monkeypatch.setattr(watch, "_working", fake_working)
    watch._stop = _StepStop(mono, max_polls=6)
    watch._run()
    assert reports == []


def test_exit_during_working_or_recheck_cannot_publish_report(sw_instance_mod, tmp_path, monkeypatch):
    """If __exit__ runs during _working() or the final stack re-check, no late stall report is emitted."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    sig = ((1, 10, "swk.py", 350, 12),)
    stop = _StepStop(mono, max_polls=6)
    watch._stop = stop
    working_called = [False]

    def fake_working() -> bool:
        mono[0] += 1.0
        working_called[0] = True
        return False

    def fake_stack_sig():
        # Simulate __exit__() firing right during the post-_working() stack capture.
        if working_called[0]:
            watch.__exit__(None, None, None)
        return sig

    monkeypatch.setattr(watch, "_stack_sig", fake_stack_sig)
    monkeypatch.setattr(watch, "_working", fake_working)
    watch._run()
    assert reports == []


def test_dead_owner_thread_ignores_reused_thread_id(sw_instance_mod, tmp_path, monkeypatch):
    """Once the original owner thread dies, a surviving watcher ignores any replacement thread reusing its ID."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)

    class _DeadThread:
        def is_alive(self) -> bool:
            return False

    watch._owner = _DeadThread()
    watch.tid = threading.get_ident()  # ID is present in sys._current_frames(), simulating thread-ID reuse
    watch._native_tid = 12345
    assert watch._stack_sig() is None
    assert watch._watched_thread_cpu() is None

    watch._stop = _StepStop(mono, max_polls=10)
    watch._run()
    assert reports == []


def test_watched_thread_cpu_reads_matching_native_thread(sw_instance_mod, tmp_path, monkeypatch):
    """_watched_thread_cpu() sums user_time + system_time only for the matching native thread ID."""
    watch = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=0)
    watch._native_tid = 4242

    fake_threads = [
        types.SimpleNamespace(id=1111, user_time=9.0, system_time=1.0),
        types.SimpleNamespace(id=4242, user_time=0.25, system_time=0.125),
    ]
    monkeypatch.setattr(
        sw_instance_mod.psutil,
        "Process",
        lambda: types.SimpleNamespace(threads=lambda: fake_threads),
    )
    assert watch._watched_thread_cpu() == pytest.approx(0.375)


def test_exited_watched_thread_does_not_report_stall(sw_instance_mod, tmp_path, monkeypatch):
    """When the watched thread no longer appears in sys._current_frames(), never report a stall."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    monkeypatch.setattr(watch, "_stack_sig", lambda: None)
    watch._stop = _StepStop(mono, max_polls=10)
    watch._run()
    assert reports == []


def test_stack_sig_captures_real_thread_stack_with_primitives_only(sw_instance_mod, tmp_path):
    """_stack_sig() distinguishes distinct call sites on a live thread and stores only primitive values."""
    ready_a = threading.Event()
    advance = threading.Event()
    ready_b = threading.Event()
    done = threading.Event()
    worker_tid: list[int] = []

    def site_a():
        ready_a.set()
        advance.wait(5.0)

    def site_b():
        ready_b.set()
        done.wait(5.0)

    def worker():
        worker_tid.append(threading.get_ident())
        site_a()
        site_b()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        assert ready_a.wait(5.0)
        watch = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=0)
        watch.tid = worker_tid[0]
        watch._owner = t

        sig_a1 = _wait_until_settled_in(watch, "site_a")
        sig_a2 = watch._stack_sig()
        assert sig_a1 == sig_a2
        for entry in sig_a1:
            assert all(isinstance(item, (int, str)) for item in entry)

        advance.set()
        assert ready_b.wait(5.0)
        sig_b = _wait_until_settled_in(watch, "site_b")
        assert sig_b != sig_a1
    finally:
        advance.set()
        done.set()
        t.join(5.0)

    assert watch._stack_sig() is None


def test_live_thread_advancing_between_calls_uses_real_stack_sig(sw_instance_mod, tmp_path, monkeypatch):
    """End-to-end check using real sys._current_frames() while a worker moves between blocking sites."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    ready_a = threading.Event()
    go_b = threading.Event()
    ready_b = threading.Event()
    done = threading.Event()
    worker_tid: list[int] = []

    def call_a():
        ready_a.set()
        go_b.wait(5.0)

    def call_b():
        ready_b.set()
        done.wait(5.0)

    def worker():
        worker_tid.append(threading.get_ident())
        call_a()
        call_b()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        assert ready_a.wait(5.0)
        watch.tid = worker_tid[0]
        watch._owner = t
        _wait_until_settled_in(watch, "call_a")

        def on_poll(poll_idx: int):
            # Move from call_a to call_b at poll 3 (15 s < 20 s) so neither site reaches stall_s=20 s.
            if poll_idx == 3:
                go_b.set()
                assert ready_b.wait(5.0)
                _wait_until_settled_in(watch, "call_b")

        watch._stop = _StepStop(mono, max_polls=6, on_poll=on_poll)  # 30 s total (> 20 s stall_s)
        watch._run()
        assert reports == []
    finally:
        go_b.set()
        done.set()
        t.join(5.0)
