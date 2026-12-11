"""Cross-platform unit tests for stall_watch progress detection in solidworks/sw_instance.py.

Loads solidworks/sw_instance.py with isolated stub modules so tests run on macOS,
Ubuntu CI, and Windows CI without polluting sys.modules or sys.path.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import psutil
import pytest

SW_INSTANCE_PATH = Path(__file__).resolve().parent / "sw_instance.py"
_REAL_MONOTONIC = time.monotonic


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
    reports: list[tuple[float, float]] = []

    monkeypatch.setattr(sw_instance_mod.time, "time", lambda: wall_clock[0])
    monkeypatch.setattr(sw_instance_mod.time, "monotonic", lambda: mono_clock[0])
    monkeypatch.setattr(sw_instance_mod.time, "process_time", lambda: cpu_proc[0])
    monkeypatch.setattr(sw_instance_mod.time, "thread_time", lambda: 0.0)

    watch = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=stall_s, poll=poll)
    watch.tid = threading.get_ident()
    monkeypatch.setattr(watch, "_sw_cpu", lambda: None)
    monkeypatch.setattr(watch, "_waiting_on_purpose", lambda: False)
    monkeypatch.setattr(watch, "_working", lambda: False)
    monkeypatch.setattr(watch, "_report", lambda idle: reports.append((mono_clock[0], idle)))
    return watch, mono_clock, wall_clock, cpu_proc, reports


def _wait_until_settled_in(watch, expected_fn: str, timeout: float = 5.0, *, require_wait: bool = True) -> tuple:
    """Wait until the watched thread's real stack is settled inside expected_fn across two reads.

    Uses _REAL_MONOTONIC so tests that freeze time.monotonic cannot hang this helper's timeout.
    """
    deadline = _REAL_MONOTONIC() + timeout
    prev = None
    while _REAL_MONOTONIC() < deadline:
        frame = sys._current_frames().get(watch.tid)
        names = []
        f = frame
        while f is not None:
            names.append(f.f_code.co_name)
            f = f.f_back
        del frame, f
        if expected_fn in names and (not require_wait or "wait" in names):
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


def test_aliased_frame_loop_with_active_solidworks_does_not_false_stall_and_rearms(sw_instance_mod, tmp_path, monkeypatch):
    """When CPython reuses a wrapper frame ID and Python CPU stays <2%, SolidWorks CPU (>10% of a core)
    across polls still suppresses false stalls and rearms after a genuine stall at exact timestamps."""
    watch, mono, _wall, cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    aliased_sig = ((101, 201, "swk.py", 350, 42),)
    sw_cpu = [10.0]

    def on_poll(poll_idx: int):
        # Polls 1..6 (t=1005..1030): SolidWorks doing 0.75 s CPU / 5 s poll (15% > 10%) -> resets `since` to 1030.
        # Polls 7..12 (t=1035..1060): SolidWorks idle (0 s CPU), aliased stack -> 1st report at t=1050 (idle=20).
        # Poll 13 (t=1065): SolidWorks resumes work (0.75 s CPU / 5 s poll) -> resets `since` to 1065 and rearms.
        # Polls 14..18 (t=1070..1090): SolidWorks idle again -> 2nd report at t=1085 (idle=20).
        if poll_idx <= 6 or poll_idx == 13:
            cpu_proc[0] += 0.003
            sw_cpu[0] += 0.75

    monkeypatch.setattr(watch, "_stack_sig", lambda: aliased_sig)
    monkeypatch.setattr(watch, "_sw_cpu", lambda: sw_cpu[0])
    watch._stop = _StepStop(mono, max_polls=18, on_poll=on_poll)
    watch._run()
    assert reports == [(1050.0, 20.0), (1085.0, 20.0)]


def test_stuck_native_call_with_low_rate_cpu_trickle_still_reports_at_stall_s(sw_instance_mod, tmp_path, monkeypatch):
    """Tiny background CPU trickle (6 ms/min inside a stuck STA COM call) with a frozen stack, idle SolidWorks,
    and active watcher-thread CPU subtracted via time.thread_time() must still report at stall_s."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=180.0, poll=5.0)
    frozen = ((101, 201, "inspect_steps.py", 44, 18),)
    script_cpu = [10.0]
    watcher_thread_cpu = [1.0]
    sw_cpu = [20.0]

    monkeypatch.setattr(sw_instance_mod.time, "process_time", lambda: script_cpu[0] + watcher_thread_cpu[0])
    monkeypatch.setattr(sw_instance_mod.time, "thread_time", lambda: watcher_thread_cpu[0])

    def on_poll(poll_idx: int):
        # 6 ms per minute = 0.5 ms per 5 s poll (0.01% script CPU), while the watcher thread burns
        # 0.25 s per 5 s poll (5% > 2%) which must be subtracted out via time.thread_time(); SW <1% CPU.
        script_cpu[0] += 0.0005
        watcher_thread_cpu[0] += 0.25
        sw_cpu[0] += 0.02

    monkeypatch.setattr(watch, "_stack_sig", lambda: frozen)
    monkeypatch.setattr(watch, "_sw_cpu", lambda: sw_cpu[0])
    watch._stop = _StepStop(mono, max_polls=120, on_poll=on_poll)  # 600 s total
    watch._run()
    assert reports == [(1180.0, 180.0)]


def test_stuck_com_call_with_frozen_stack_reports_stall_once(sw_instance_mod, tmp_path, monkeypatch):
    """A genuine COM hang keeps the same call stack and ~0% CPU for >= stall_s and reports once."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=180.0, poll=5.0)
    frozen = ((101, 201, "swk.py", 350, 42),)
    monkeypatch.setattr(watch, "_stack_sig", lambda: frozen)
    watch._stop = _StepStop(mono, max_polls=50)  # 250 s frozen
    watch._run()
    assert reports == [(1180.0, 180.0)]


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
    assert reports == [(1020.0, 20.0)]


def test_recovery_after_stall_rearms_watch_for_subsequent_stall(sw_instance_mod, tmp_path, monkeypatch):
    """After a hung call returns (stack changes), a later genuine stall is reported again at exact timestamps."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    sig = [(1, 10, "a.py", 10, 2)]

    def on_poll(poll_idx: int):
        if poll_idx == 6:  # t=1030: recovered and moved to a new call -> next stall at t=1050
            sig[0] = (2, 20, "b.py", 30, 8)

    monkeypatch.setattr(watch, "_stack_sig", lambda: sig[0])
    watch._stop = _StepStop(mono, max_polls=12, on_poll=on_poll)
    watch._run()
    assert reports == [(1020.0, 20.0), (1050.0, 20.0)]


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


def test_solidworks_cpu_progress_during_working_check_suppresses_report(sw_instance_mod, tmp_path, monkeypatch):
    """SolidWorks CPU progress during _working() suppresses reporting even when Python CPU is 0 and stack aliases."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    aliased_sig = ((1, 10, "swk.py", 350, 12),)
    sw_cpu = [5.0]

    def fake_working() -> bool:
        mono[0] += 1.0
        sw_cpu[0] += 0.25  # 25% of a core during the 1 s sample
        return False

    monkeypatch.setattr(watch, "_stack_sig", lambda: aliased_sig)
    monkeypatch.setattr(watch, "_sw_cpu", lambda: sw_cpu[0])
    monkeypatch.setattr(watch, "_working", fake_working)
    watch._stop = _StepStop(mono, max_polls=6)
    watch._run()
    assert reports == []


def test_exit_during_recheck_or_report_probe_suppresses_write_and_never_blocks(sw_instance_mod, tmp_path, monkeypatch):
    """__exit__() must never block on a slow/hung _report() Windows probe, and stopping mid-probe suppresses output."""
    watch = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=20.0, poll=5.0)
    watch.tid = threading.get_ident()
    watch._stop = threading.Event()

    entered_probe = threading.Event()
    release_probe = threading.Event()
    said: list[str] = []

    def blocking_windows(_pid):
        entered_probe.set()
        release_probe.wait(5.0)
        return []

    monkeypatch.setattr(sw_instance_mod, "windows", blocking_windows)
    monkeypatch.setattr(sw_instance_mod, "answers", lambda _pid: True)
    monkeypatch.setattr(sw_instance_mod, "hider_log", lambda _pid: str(tmp_path / "missing.log"))
    monkeypatch.setattr(sw_instance_mod, "_holds_solve_lock", lambda: "")
    monkeypatch.setattr(sw_instance_mod, "_say", lambda *a: said.append(" ".join(str(x) for x in a)))

    t = threading.Thread(target=watch._report, args=(180.0,), daemon=True)
    t.start()
    try:
        assert entered_probe.wait(5.0)
        t0 = _REAL_MONOTONIC()
        watch.__exit__(None, None, None)
        assert _REAL_MONOTONIC() - t0 < 0.2  # non-blocking even while _report() is blocked in windows()
    finally:
        release_probe.set()
        t.join(5.0)

    assert watch.reports == []
    assert list(tmp_path.glob("stall_*.txt")) == []
    assert said == []


def test_exit_during_report_formatting_suppresses_all_outputs_and_never_blocks(sw_instance_mod, tmp_path, monkeypatch):
    """If __exit__() runs while _report() is formatting text after probes finish, nothing is written or logged."""
    claims_dir = tmp_path / "claims"
    watch = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=20.0, poll=5.0)
    watch.tid = threading.get_ident()
    watch._stop = threading.Event()

    entered_format = threading.Event()
    release_format = threading.Event()
    said: list[str] = []

    def blocking_format_list(_stack):
        entered_format.set()
        release_format.wait(5.0)
        return ["  File 'swk.py', line 350"]

    monkeypatch.setattr(watch, "_stack_sig", lambda: ((101, 201, "swk.py", 350, 42),))
    monkeypatch.setattr(watch, "_sw_cpu", lambda: 10.0)
    monkeypatch.setattr(sw_instance_mod.time, "process_time", lambda: 10.0)
    monkeypatch.setattr(sw_instance_mod.time, "thread_time", lambda: 0.0)
    monkeypatch.setattr(sw_instance_mod, "windows", lambda _pid: [])
    monkeypatch.setattr(sw_instance_mod, "answers", lambda _pid: True)
    monkeypatch.setattr(sw_instance_mod, "hider_log", lambda _pid: str(tmp_path / "missing.log"))
    monkeypatch.setattr(sw_instance_mod, "_holds_solve_lock", lambda: "")
    monkeypatch.setattr(sw_instance_mod, "_claims", lambda: types.SimpleNamespace(claims_dir=lambda: str(claims_dir)))
    monkeypatch.setattr(sw_instance_mod.traceback, "format_list", blocking_format_list)
    monkeypatch.setattr(sw_instance_mod, "_say", lambda *a: said.append(" ".join(str(x) for x in a)))

    t = threading.Thread(target=watch._report, args=(180.0,), daemon=True)
    t.start()
    try:
        assert entered_format.wait(5.0)
        t0 = _REAL_MONOTONIC()
        watch.__exit__(None, None, None)
        assert _REAL_MONOTONIC() - t0 < 0.2
    finally:
        release_format.set()
        t.join(5.0)

    assert watch.reports == []
    assert list(tmp_path.glob("stall_*.txt")) == []
    assert not (claims_dir / "runs.log").exists()
    assert said == []


def test_exit_during_report_publish_waits_so_no_output_occurs_after_exit(sw_instance_mod, tmp_path, monkeypatch):
    """If _report() already entered its publish critical section before __exit__(), __exit__() waits for publish
    to finish so no stall file, runs.log entry, or STALLED line is ever emitted after __exit__() returns."""
    claims_dir = tmp_path / "claims"
    watch = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=20.0, poll=5.0)
    watch.tid = threading.get_ident()
    watch._stop = threading.Event()

    entered_write = threading.Event()
    release_write = threading.Event()
    exit_returned = threading.Event()
    events: list[str] = []

    orig_write_text = Path.write_text

    def slow_write_text(self_path, data, *args, **kwargs):
        if self_path.parent == tmp_path and self_path.name.startswith("stall_"):
            entered_write.set()
            release_write.wait(5.0)
            events.append("write_text")
        return orig_write_text(self_path, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", slow_write_text)
    monkeypatch.setattr(watch, "_stack_sig", lambda: ((101, 201, "swk.py", 350, 42),))
    monkeypatch.setattr(watch, "_sw_cpu", lambda: 10.0)
    monkeypatch.setattr(sw_instance_mod.time, "process_time", lambda: 10.0)
    monkeypatch.setattr(sw_instance_mod.time, "thread_time", lambda: 0.0)
    monkeypatch.setattr(sw_instance_mod, "windows", lambda _pid: [])
    monkeypatch.setattr(sw_instance_mod, "answers", lambda _pid: True)
    monkeypatch.setattr(sw_instance_mod, "hider_log", lambda _pid: str(tmp_path / "missing.log"))
    monkeypatch.setattr(sw_instance_mod, "_holds_solve_lock", lambda: "")
    monkeypatch.setattr(sw_instance_mod, "_claims", lambda: types.SimpleNamespace(claims_dir=lambda: str(claims_dir)))
    monkeypatch.setattr(sw_instance_mod, "_say", lambda *a: events.append("say"))

    report_thread = threading.Thread(target=watch._report, args=(180.0,), daemon=True)
    report_thread.start()
    try:
        assert entered_write.wait(5.0)

        def call_exit():
            watch.__exit__(None, None, None)
            events.append("exit_returned")
            exit_returned.set()

        exit_thread = threading.Thread(target=call_exit, daemon=True)
        exit_thread.start()
        try:
            # __exit__ must wait until the in-flight publish finishes.
            assert not exit_returned.wait(0.05)
            release_write.set()
            assert exit_returned.wait(5.0)
        finally:
            release_write.set()
            exit_thread.join(5.0)
    finally:
        release_write.set()
        report_thread.join(5.0)

    assert events == ["write_text", "say", "exit_returned"]
    assert len(watch.reports) == 1
    assert (claims_dir / "runs.log").exists()


def test_exit_does_not_block_indefinitely_on_hung_report_io_and_suppresses_later_sinks(
    sw_instance_mod, tmp_path, monkeypatch
):
    """If report file I/O hangs (e.g. blocked FIFO or stalled disk), __exit__() returns after its bounded wait
    so job cleanup is never delayed indefinitely, and later sinks (runs.log, _say) are suppressed on unblock."""
    claims_dir = tmp_path / "claims"
    watch = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=20.0, poll=5.0, exit_wait_s=0.1)
    watch.tid = threading.get_ident()
    watch._stop = threading.Event()

    entered_write = threading.Event()
    release_write = threading.Event()
    said: list[str] = []

    orig_write_text = Path.write_text

    def hung_write_text(self_path, data, *args, **kwargs):
        if self_path.parent == tmp_path and self_path.name.startswith("stall_"):
            entered_write.set()
            release_write.wait(5.0)
        return orig_write_text(self_path, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", hung_write_text)
    monkeypatch.setattr(watch, "_stack_sig", lambda: ((101, 201, "swk.py", 350, 42),))
    monkeypatch.setattr(watch, "_sw_cpu", lambda: 10.0)
    monkeypatch.setattr(sw_instance_mod, "_solving", lambda _pid: False)
    monkeypatch.setattr(sw_instance_mod.time, "process_time", lambda: 10.0)
    monkeypatch.setattr(sw_instance_mod.time, "thread_time", lambda: 0.0)
    monkeypatch.setattr(sw_instance_mod, "windows", lambda _pid: [])
    monkeypatch.setattr(sw_instance_mod, "answers", lambda _pid: True)
    monkeypatch.setattr(sw_instance_mod, "hider_log", lambda _pid: str(tmp_path / "missing.log"))
    monkeypatch.setattr(sw_instance_mod, "_holds_solve_lock", lambda: "")
    monkeypatch.setattr(sw_instance_mod, "_claims", lambda: types.SimpleNamespace(claims_dir=lambda: str(claims_dir)))
    monkeypatch.setattr(sw_instance_mod, "_say", lambda *a: said.append(" ".join(str(x) for x in a)))

    report_thread = threading.Thread(target=watch._report, args=(180.0,), daemon=True)
    report_thread.start()
    try:
        assert entered_write.wait(5.0)
        t0 = _REAL_MONOTONIC()
        watch.__exit__(None, None, None)
        elapsed = _REAL_MONOTONIC() - t0
        assert elapsed < 0.6  # bounded exit even while write_text remains blocked
    finally:
        release_write.set()
        report_thread.join(5.0)

    assert watch.reports == []
    assert not (claims_dir / "runs.log").exists()
    assert said == []


@pytest.mark.parametrize("mode", ["stack", "python_cpu", "sw_cpu", "solving"])
def test_progress_during_report_probes_suppresses_report_and_rearms(sw_instance_mod, tmp_path, monkeypatch, mode):
    """If the blocked COM call returns, uses CPU, or spawns a solver while windows()/answers() runs in _report(),
    _report() aborts without writing/logging and _run() resets so a later genuine stall still reports."""
    claims_dir = tmp_path / "claims"
    wall_clock = [1_700_000_000.0]
    mono_clock = [1000.0]
    cpu_proc = [10.0]
    sw_cpu = [20.0]
    solving = [False]
    sig = [((1, 10, "swk.py", 350, 12),)]
    said: list[str] = []
    probe_calls = [0]

    monkeypatch.setattr(sw_instance_mod.time, "time", lambda: wall_clock[0])
    monkeypatch.setattr(sw_instance_mod.time, "monotonic", lambda: mono_clock[0])
    monkeypatch.setattr(sw_instance_mod.time, "process_time", lambda: cpu_proc[0])
    monkeypatch.setattr(sw_instance_mod.time, "thread_time", lambda: 0.0)
    monkeypatch.setattr(sw_instance_mod, "_solving", lambda _pid: solving[0])
    monkeypatch.setattr(sw_instance_mod, "windows", lambda _pid: [])
    monkeypatch.setattr(sw_instance_mod, "hider_log", lambda _pid: str(tmp_path / "missing.log"))
    monkeypatch.setattr(sw_instance_mod, "_holds_solve_lock", lambda: "")
    monkeypatch.setattr(sw_instance_mod, "_claims", lambda: types.SimpleNamespace(claims_dir=lambda: str(claims_dir)))
    monkeypatch.setattr(sw_instance_mod, "_say", lambda *a: said.append(" ".join(str(x) for x in a)))

    def fake_answers(_pid):
        probe_calls[0] += 1
        mono_clock[0] += 2.0  # answers() SendMessageTimeoutW took 2 s
        if probe_calls[0] == 1:
            if mode == "stack":
                sig[0] = ((2, 20, "swk.py", 380, 24),)
            elif mode == "python_cpu":
                cpu_proc[0] += 0.2  # 10% > 2% during the 2 s probe
            elif mode == "sw_cpu":
                sw_cpu[0] += 0.5  # 25% > 10% during the 2 s probe
            elif mode == "solving":
                solving[0] = True
        else:
            solving[0] = False
        return True

    def on_poll(_poll_idx: int):
        # After the solver-suppressed probe resets the watch, the solver finishes so the next stall is genuine.
        if probe_calls[0] == 1 and solving[0]:
            solving[0] = False

    monkeypatch.setattr(sw_instance_mod, "answers", fake_answers)

    watch = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=20.0, poll=5.0)
    watch.tid = threading.get_ident()
    monkeypatch.setattr(watch, "_stack_sig", lambda: sig[0])
    monkeypatch.setattr(watch, "_sw_cpu", lambda: sw_cpu[0])
    monkeypatch.setattr(watch, "_waiting_on_purpose", lambda: False)
    monkeypatch.setattr(watch, "_working", lambda: False)
    monkeypatch.setattr(watch, "_where", lambda: ([], "swk.py:350 Select2"))

    # First 4 polls (20 s): enters _report() -> progress during answers() -> suppressed & reset!
    # Next 4 polls (20 s): genuinely stuck -> enters _report() again -> writes 1 stall report!
    watch._stop = _StepStop(mono_clock, max_polls=9, on_poll=on_poll)
    watch._run()

    assert probe_calls[0] == 2
    assert len(watch.reports) == 1
    assert len(list(tmp_path.glob("stall_*.txt"))) == 1
    assert len((claims_dir / "runs.log").read_text(encoding="utf-8").splitlines()) == 1
    assert len(said) == 1
    assert "STALLED 20 s" in said[0]


def test_dead_owner_and_mid_lookup_death_reject_reused_thread_id(sw_instance_mod, tmp_path, monkeypatch):
    """Both an already-dead owner and an owner that dies mid-lookup reject any replacement thread reusing its ID."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)

    class _ToggleThread:
        def __init__(self, alive: bool):
            self.alive = alive

        def is_alive(self) -> bool:
            return self.alive

    # Case 1: already dead before lookup.
    watch._owner = _ToggleThread(False)
    watch.tid = threading.get_ident()
    assert watch._owner_frame() is None
    assert watch._stack_sig() is None
    assert watch._where() == ([], "?")
    assert watch._waiting_on_purpose() is False

    # Case 2: alive before sys._current_frames(), dies during lookup while replacement frame exists under same tid.
    owner = _ToggleThread(True)
    watch._owner = owner
    real_current_frames = sys._current_frames

    def dying_current_frames():
        frames = real_current_frames()
        owner.alive = False
        return frames

    monkeypatch.setattr(sw_instance_mod.sys, "_current_frames", dying_current_frames)
    assert watch._owner_frame() is None
    owner.alive = True
    assert watch._where() == ([], "?")
    owner.alive = True
    assert watch._stack_sig() is None
    owner.alive = True
    assert watch._waiting_on_purpose() is False

    # Case 3: _run() exits without reporting when owner is dead.
    owner.alive = False
    watch._stop = _StepStop(mono, max_polls=10)
    watch._run()
    assert reports == []


def test_sw_cpu_reads_user_plus_system_and_handles_psutil_error(sw_instance_mod, tmp_path, monkeypatch):
    """_sw_cpu() sums user + system CPU seconds for self.pid and returns None on psutil.Error."""
    watch = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=0)
    monkeypatch.setattr(
        sw_instance_mod.psutil,
        "Process",
        lambda pid: types.SimpleNamespace(cpu_times=lambda: types.SimpleNamespace(user=1.25, system=0.5)),
    )
    assert watch._sw_cpu() == pytest.approx(1.75)

    def _boom(_pid):
        raise psutil.NoSuchProcess(_pid)

    monkeypatch.setattr(sw_instance_mod.psutil, "Process", _boom)
    assert watch._sw_cpu() is None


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


@pytest.mark.skipif(not hasattr(sys, "monitoring"), reason="requires sys.monitoring (Python 3.12+)")
def test_aliased_same_site_native_calls_with_zero_cpu_do_not_false_stall(sw_instance_mod, tmp_path, monkeypatch):
    """Repeated native calls from the exact same aliased wrapper frame at 0% Python and SolidWorks CPU
    must not trigger false STALLED reports (one-shot sys.monitoring detects each completed call)."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    monkeypatch.setattr(watch, "_sw_cpu", lambda: 10.0)  # 0% SolidWorks CPU

    r_fd, w_fd = os.pipe()
    in_call = threading.Event()
    completed = threading.Event()
    worker_tid: list[int] = []
    seen_sigs: list[tuple] = []

    def same_site_native_call() -> bytes:
        in_call.set()
        return os.read(r_fd, 1)

    def worker():
        worker_tid.append(threading.get_ident())
        while True:
            data = same_site_native_call()
            completed.set()
            if data == b"q" or not data:
                break

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        assert in_call.wait(5.0)
        watch.tid = worker_tid[0]
        watch._owner = t
        seen_sigs.append(_wait_until_settled_in(watch, "same_site_native_call", require_wait=False))

        def on_poll(_poll_idx: int):
            # Complete one native call per poll and re-enter the exact same wrapper site.
            in_call.clear()
            completed.clear()
            os.write(w_fd, b"x")
            assert completed.wait(5.0)
            assert in_call.wait(5.0)
            seen_sigs.append(_wait_until_settled_in(watch, "same_site_native_call", require_wait=False))

        watch._stop = _StepStop(mono, max_polls=8, on_poll=on_poll)  # 40 s total (> 20 s stall_s)
        watch._run()
        assert reports == []
        # Confirm we actually exercised frame reuse (or at least repeated identical call sites).
        assert len(seen_sigs) >= 2
    finally:
        try:
            os.write(w_fd, b"q")
        except OSError:
            pass
        t.join(5.0)
        os.close(r_fd)
        os.close(w_fd)


def test_same_site_native_call_that_actually_hangs_still_reports_stall(sw_instance_mod, tmp_path, monkeypatch):
    """With the one-shot sys.monitoring probe armed, a genuine hang inside a native call still reports at stall_s."""
    watch, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    monkeypatch.setattr(watch, "_sw_cpu", lambda: 10.0)

    r_fd, w_fd = os.pipe()
    in_call = threading.Event()
    worker_tid: list[int] = []

    def hung_native_call() -> bytes:
        in_call.set()
        return os.read(r_fd, 1)

    def worker():
        worker_tid.append(threading.get_ident())
        hung_native_call()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        assert in_call.wait(5.0)
        watch.tid = worker_tid[0]
        watch._owner = t
        _wait_until_settled_in(watch, "hung_native_call", require_wait=False)

        watch._stop = _StepStop(mono, max_polls=6)  # 30 s genuinely hung (> 20 s stall_s)
        watch._run()
        assert reports == [(1020.0, 20.0)]
    finally:
        try:
            os.write(w_fd, b"q")
        except OSError:
            pass
        t.join(5.0)
        os.close(r_fd)
        os.close(w_fd)


def test_wait_until_settled_in_times_out_even_with_frozen_monotonic(sw_instance_mod, tmp_path, monkeypatch):
    """_wait_until_settled_in() uses the real monotonic clock so a frozen fake clock cannot hang CI."""
    watch, _mono, _wall, _cpu_proc, _reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch)
    t0 = _REAL_MONOTONIC()
    with pytest.raises(AssertionError, match="did not settle"):
        _wait_until_settled_in(watch, "nonexistent_frame_name", timeout=0.05)
    assert _REAL_MONOTONIC() - t0 < 1.0


@pytest.mark.skipif(not hasattr(sys, "monitoring"), reason="requires sys.monitoring (Python 3.12+)")
def test_concurrent_watch_executing_other_threads_wrapper_does_not_suppress_progress(
    sw_instance_mod, tmp_path, monkeypatch
):
    """When a second watched thread executes thread 1's monitored wrapper, it must not disable thread 1's events."""
    watch1, mono, _wall, _cpu_proc, reports = _make_watch(sw_instance_mod, tmp_path, monkeypatch, stall_s=20.0, poll=5.0)
    monkeypatch.setattr(watch1, "_sw_cpu", lambda: 10.0)

    r1, w1 = os.pipe()
    r2, w2 = os.pipe()
    in_call1 = threading.Event()
    done1 = threading.Event()
    t2_ready = threading.Event()
    t2_step = threading.Event()
    t2_stepped = threading.Event()
    t2_quit = threading.Event()
    tid1_box: list[int] = []
    tid2_box: list[int] = []

    def shared_wrapper(fd: int, notify: threading.Event | None) -> bytes:
        if notify is not None:
            notify.set()
        return os.read(fd, 1)

    def worker1():
        tid1_box.append(threading.get_ident())
        while True:
            data = shared_wrapper(r1, in_call1)
            done1.set()
            if data == b"q" or not data:
                break

    def worker2():
        tid2_box.append(threading.get_ident())
        t2_ready.set()
        while t2_step.wait(5.0):
            t2_step.clear()
            if t2_quit.is_set():
                break
            shared_wrapper(r2, None)
            t2_stepped.set()

    t1 = threading.Thread(target=worker1, daemon=True)
    t2 = threading.Thread(target=worker2, daemon=True)
    t1.start()
    t2.start()
    watch2 = sw_instance_mod.stall_watch(pid=3153, folder=tmp_path, stall_s=20.0, poll=5.0)
    try:
        assert in_call1.wait(5.0)
        assert t2_ready.wait(5.0)
        watch1.tid = tid1_box[0]
        watch1._owner = t1
        watch2.tid = tid2_box[0]
        watch2._owner = t2
        _wait_until_settled_in(watch1, "shared_wrapper", require_wait=False)

        # Register watch2 as an active concurrent watch armed on a DIFFERENT code object (worker2),
        # then have worker2 execute shared_wrapper on every poll before worker1 completes its call.
        sw_instance_mod._PROGRESS_MONITOR.register(watch2)
        sw_instance_mod._PROGRESS_MONITOR.arm(watch2, worker2.__code__)

        def on_poll(_poll_idx: int):
            t2_stepped.clear()
            os.write(w2, b"x")
            t2_step.set()
            assert t2_stepped.wait(5.0)

            in_call1.clear()
            done1.clear()
            os.write(w1, b"x")
            assert done1.wait(5.0)
            assert in_call1.wait(5.0)
            _wait_until_settled_in(watch1, "shared_wrapper", require_wait=False)

        watch1._stop = _StepStop(mono, max_polls=8, on_poll=on_poll)
        watch1._run()
        assert reports == []
    finally:
        sw_instance_mod._PROGRESS_MONITOR.unregister(watch2)
        t2_quit.set()
        t2_step.set()
        for wfd in (w1, w2):
            try:
                os.write(wfd, b"q")
            except OSError:
                pass
        t1.join(5.0)
        t2.join(5.0)
        for fd in (r1, w1, r2, w2):
            os.close(fd)


@pytest.mark.skipif(not hasattr(sys, "monitoring"), reason="requires sys.monitoring (Python 3.12+)")
def test_equal_distinct_code_objects_do_not_leave_stale_monitoring_events(sw_instance_mod, tmp_path):
    """Two distinct code objects that compare equal must both be disarmed on unregister so a later tool
    acquiring the freed tool_id receives zero stale events."""
    src = "def f():\n    x = 1\n    return x + 1\n"
    ns1: dict = {}
    ns2: dict = {}
    exec(compile(src, "<eq_probe>", "exec"), ns1)
    exec(compile(src, "<eq_probe>", "exec"), ns2)
    f1, f2 = ns1["f"], ns2["f"]
    assert f1.__code__ == f2.__code__ and f1.__code__ is not f2.__code__

    mon_mgr = sw_instance_mod._PROGRESS_MONITOR
    w1 = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=0)
    w2 = sw_instance_mod.stall_watch(pid=3153, folder=tmp_path, stall_s=0)
    w1.tid, w2.tid = 10001, 10002
    mon_mgr.register(w1)
    mon_mgr.register(w2)
    tool_id = mon_mgr._tool_id
    assert tool_id is not None
    try:
        mon_mgr.arm(w1, f1.__code__)
        mon_mgr.arm(w2, f2.__code__)
    finally:
        mon_mgr.unregister(w1)
        mon_mgr.unregister(w2)

    assert mon_mgr._tool_id is None
    stale_hits: list[tuple] = []
    mon = sys.monitoring
    mon.use_tool_id(tool_id, "reused_tool_check")
    try:
        mon.register_callback(tool_id, mon.events.LINE, lambda c, off: stale_hits.append((id(c), off)) or None)
        assert f1() == 2
        assert f2() == 2
        assert stale_hits == []
    finally:
        mon.register_callback(tool_id, mon.events.LINE, None)
        mon.free_tool_id(tool_id)


@pytest.mark.skipif(not hasattr(sys, "monitoring"), reason="requires sys.monitoring (Python 3.12+)")
def test_rearming_progress_probe_does_not_reactivate_other_tools_disabled_events(sw_instance_mod, tmp_path):
    """Arming/rearming _PROGRESS_MONITOR must never call restart_events() or reactivate another tool's DISABLE."""
    mon = sys.monitoring
    other_id = next((i for i in (3, 4, 2, 1, 5, 0) if mon.get_tool(i) is None), None)
    assert other_id is not None

    def other_fn():
        a = 1
        return a + 2

    def target_fn():
        b = 3
        return b + 4

    other_hits: list[int] = []
    mon.use_tool_id(other_id, "other_disabled_tool")
    w = sw_instance_mod.stall_watch(pid=3152, folder=tmp_path, stall_s=0)
    w.tid = 10003
    try:
        mon.register_callback(other_id, mon.events.LINE, lambda _c, off: other_hits.append(off) or mon.DISABLE)
        mon.set_local_events(other_id, other_fn.__code__, mon.events.LINE)
        assert other_fn() == 3
        hits_after_disable = len(other_hits)
        assert hits_after_disable > 0

        sw_instance_mod._PROGRESS_MONITOR.register(w)
        try:
            sw_instance_mod._PROGRESS_MONITOR.arm(w, target_fn.__code__)
            assert target_fn() == 7
            sw_instance_mod._PROGRESS_MONITOR.arm(w, target_fn.__code__)
            assert other_fn() == 3
            assert len(other_hits) == hits_after_disable
        finally:
            sw_instance_mod._PROGRESS_MONITOR.unregister(w)
    finally:
        mon.set_local_events(other_id, other_fn.__code__, 0)
        mon.register_callback(other_id, mon.events.LINE, None)
        mon.free_tool_id(other_id)
