"""Run a dedicated SolidWorks instance per session and talk to it by process ID.

    from sw_instance import launch

    with launch() as inst:      # hidden; a launch can still take focus briefly (RULES.md)
        sw = inst.sw
        ...

Read RULES.md first. launch() starts a new SLDWORKS.exe and attaches through the
Running Object Table entry for that PID, so it can never reach another session's
instance. Never use GetActiveObject or Dispatch('SldWorks.Application').
"""
import atexit
import ctypes
import ctypes.wintypes as wt
import msvcrt
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import weakref
from pathlib import Path

import psutil
import pythoncom
import win32com.client as wc
import win32con
import win32gui
import win32process

_PC_DIR = Path(__file__).resolve().parents[1] / "pc"
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))
try:
    from config import heavy_lock_from_config as _heavy_lock_from_config  # noqa: E402

    _DEFAULT_SOLVE_LOCK = str(_heavy_lock_from_config())
except Exception:  # noqa: BLE001 - keep sw_instance importable even if copied standalone
    _DEFAULT_SOLVE_LOCK = r"C:\Temp\cad-daddy\fea_solve.lock"

EXE = r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe"
SIM_DLL = r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\Simulation\cosworks.dll"
SIM_DIR = os.path.normcase(os.path.dirname(SIM_DLL))
LOCK = os.path.join(tempfile.gettempdir(), "sw_instance_launch.lock")
SOLVERS = ("cwanalysisproc.exe", "star.exe")
STALL_S = 180  # a call out this long with SolidWorks idle is written up (stall_watch)
# One large solve at a time on the CAD workstation (RULES.md, rule 6). Resolved from FEA_SOLVE_LOCK,
# cad_daddy.toml, C:\joe\.fea_solve.lock where C:\joe exists, else %TEMP%\fea_solve.lock.
SOLVE_LOCK = _DEFAULT_SOLVE_LOCK


class _LaunchLock:
    """Two SolidWorks processes started together can hang at startup, so launches queue across sessions."""

    def __init__(self, timeout, path=LOCK, what="another SolidWorks launch"):
        self.timeout, self.path, self.what = timeout, path, what

    def __enter__(self):
        self.f = open(self.path, "a+b")
        start = time.time()
        while True:
            try:
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
                return self
            except OSError:
                if time.time() - start > self.timeout:
                    self.f.close()
                    raise RuntimeError(f"timed out waiting for {self.what} to finish")
                time.sleep(1)

    def __exit__(self, *exc):
        self.f.seek(0)
        msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
        self.f.close()


class NotAnswering(RuntimeError):
    """The instance is running but not answering: mid-solve, stuck behind a hidden dialog, or half-closed."""


def _top_windows(pid):
    tops = []

    def find(h, _):
        if win32process.GetWindowThreadProcessId(h)[1] == pid:
            tops.append(h)
        return True

    win32gui.EnumWindows(find, None)
    return tops


def answers(pid, wait=3.0):
    """True if this PID's window thread answers a null message within `wait` seconds. Sends nothing else.

    A solving instance does not answer until the solve ends. A half-closed one has no windows left and never will.
    """
    tops = _top_windows(pid)
    try:
        # A window can be destroyed between the listing and the look, while its instance is closing.
        main = [h for h in tops if win32gui.GetClassName(h).startswith("Afx:")] or tops
    except win32gui.error:
        return False
    if not main:
        return False
    try:
        win32gui.SendMessageTimeout(main[0], win32con.WM_NULL, 0, 0, win32con.SMTO_ABORTIFHUNG, int(wait * 1000))
        return True
    except win32gui.error:
        return False


def _wait_answers(pid, seconds):
    end = time.time() + seconds
    while True:
        if answers(pid):
            return True
        if time.time() >= end or _started(pid) is None:
            return False
        time.sleep(2)


def kill_tree(pid, started):
    """Force-stop this process and everything it started (cwanalysisproc, star, sldProcMon, sldexitapp).

    Only the process with this exact start time, because Windows reuses pids. Returns the pids stopped.
    """
    if started is None or _started(pid) != started:
        return []
    try:
        root = psutil.Process(pid)
        procs = root.children(recursive=True) + [root]
    except psutil.Error:
        return []
    for p in reversed(procs):  # the instance first, so it cannot start anything new
        try:
            p.kill()
        except psutil.Error:
            pass
    _, left = psutil.wait_procs(procs, timeout=15)
    # A process already exiting refuses to be terminated (taskkill: "no running instance of the task") while its
    # last thread spins in user code for ever. Ending its threads lets the exit finish.
    for p in left:
        try:
            for t in p.threads():
                h = ctypes.windll.kernel32.OpenThread(0x0001, False, t.id)  # THREAD_TERMINATE
                if h:
                    ctypes.windll.kernel32.TerminateThread(h, 1)
                    ctypes.windll.kernel32.CloseHandle(h)
        except psutil.Error:
            pass
    psutil.wait_procs(left, timeout=15)
    return [p.pid for p in procs if not p.is_running()]


def _deadline(seconds, on_expire, fn):
    """Run one blocking COM call. If it has not returned after `seconds`, run on_expire() from another thread.

    COM gives an outgoing call no timeout of its own, so a hung instance holds its caller for ever.
    """
    done = threading.Event()

    def dog():
        if not done.wait(seconds):
            on_expire()

    threading.Thread(target=dog, daemon=True).start()
    try:
        return fn()
    finally:
        done.set()


def status():
    """Every SLDWORKS.exe on this machine: (pid, age s, threads, windows, private MB, answers). Looks, never touches."""
    rows = []
    for p in psutil.process_iter(["name"]):
        if (p.info["name"] or "").lower() != "sldworks.exe":
            continue
        try:
            rows.append(
                (
                    p.pid,
                    round(time.time() - p.create_time()),
                    p.num_threads(),
                    len(_top_windows(p.pid)),
                    round(p.memory_info().private / 2**20),
                    answers(p.pid),
                )
            )
        except psutil.Error:
            pass
    return rows


def owner_file(pid):
    return os.path.join(tempfile.gettempdir(), f"sw_owner_{pid}.txt")


def _write_owner(pid, started):
    """Record this Python process as the client driving that instance: "sw_start client_pid client_start"."""
    try:
        with open(owner_file(pid), "w") as f:
            f.write(f"{started!r} {os.getpid()} {_started(os.getpid())!r}")
    except OSError:
        pass


def _drop_owner(pid):
    try:
        os.remove(owner_file(pid))
    except OSError:
        pass
    try:
        _claims().drop_instance(_claims().claims_dir(), pid)
    except Exception:
        pass


def _claims():
    """pc/claims.py, which is stdlib only. Imported late so this module still loads if it is missing."""
    here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pc")
    if here not in sys.path:
        sys.path.insert(0, here)
    import claims

    return claims


def _note_instance(pid, started):
    """Leave a note saying which worktree and command drive this instance, so `--status` and `claims.py who <pid>` name
    an owner even when the session made no claim. Never raises: a note must not stop a launch."""
    try:
        c = _claims()
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        c.note_instance(c.claims_dir(), pid, started, repo, os.getpid(), " ".join(sys.argv) or sys.executable, time.time())
    except Exception:
        pass


def who(pid):
    """One line on who drives this instance: its claim if it has one, else the note its launcher left, else ''."""
    try:
        c = _claims()
        d = c.claims_dir()
        for claim in c.load_all(d):
            if claim.get("sw_pid") == pid and not claim.get("broken"):
                return f"claimed by {claim['session']}: {claim.get('status', '')}"
        n = c.instance_note(d, pid, _started(pid))
        if n:
            if pid == keeper_pid():
                return n["command"]
            return f"no claim; {n['worktree']} (client PID {n['client_pid']}): {n['command']}"
    except Exception:
        pass
    return ""


def _owner_alive(pid):
    """True if a client process is still driving this instance: the one in its owner file, or the one that started it.

    A client blocked in a long COM call (mesh, rebuild, reading a result back) is alive. One killed mid-call is not.
    """
    try:
        with open(owner_file(pid)) as f:
            sw_started, client, client_started = f.read().split()
        if sw_started == repr(_started(pid)) and repr(_started(int(client))) == client_started:
            return True
    except (OSError, ValueError):
        pass
    try:
        parent = psutil.Process(pid).parent()  # None once the launching process has gone, even if its pid was reused
        return parent is not None and parent.is_running()
    except psutil.Error:
        return False


def _solving(pid):
    """True if this instance has a Simulation solver running under it."""
    try:
        return any(c.name().lower() in SOLVERS for c in psutil.Process(pid).children(recursive=True))
    except psutil.Error:
        return False


def classify(answers_now, windows, solving, owner_alive):
    """What an instance is doing, from what can be seen without touching it.

    idle     answers.
    solving  not answering, a solver process runs under it. Healthy.
    busy     not answering, a live client is driving it (mesh, rebuild, reading a result back). Healthy.
    orphan   not answering, still has its windows, but no solver and no live client: finishing a call whose client
             was killed, or stuck. It may recover.
    zombie   not answering and no windows left: half-closed. It never recovers.
    """
    if answers_now:
        return "idle"
    if windows == 0:
        return "zombie"
    if solving:
        return "solving"
    if owner_alive:
        return "busy"
    return "orphan"


def state(row):
    """classify() for one row of status()."""
    pid, _age, _threads, windows, _mb, ok = row
    return classify(ok, windows, (not ok) and _solving(pid), (not ok) and _owner_alive(pid))


def _others(own_pid=None):
    """Other instances that are not answering, as (pid, state). The first 30 s of a process are its own startup."""
    return [(row[0], state(row)) for row in status() if row[0] != own_pid and not row[5] and row[1] > 30]


def _zombies(others, settle=20):
    """The pids among `others` that are half-closed, and stay so for `settle` seconds.

    An instance in an ordinary exit also has no windows and does not answer, for a few seconds. Only one that
    stays that way stalls launches, so a launch must not be refused, or stopped half way, for the first kind.
    """
    dead = [pid for pid, what in others if what == "zombie"]
    end = time.time() + settle
    while dead and time.time() < end:
        time.sleep(5)
        still = {pid for pid, what in _others() if what == "zombie"}
        dead = [pid for pid in dead if pid in still]
    return dead


def _zombie_error(pids):
    return RuntimeError(
        f"SolidWorks PID {pids} is half-closed (no windows, not answering) and stalls every launch. "
        f"Its owner must end_session() it, or run: taskkill /PID {pids[0]} /T /F"
    )


_READY_AT = {}       # pid -> time.time() when launch() saw StartupProcessCompleted
_WELCOME_CLOSED = set()  # pids whose startup Welcome screen has already been closed


def close_welcome(pid):
    """Close this PID's startup Welcome dialog. Hidden, it still holds a STEP import: LoadFile4 loads the file and
    never returns (measured 2026-11-15). A new document dismisses it too; this needs none. Returns how many it closed.
    """
    hit = []

    def find(h, _):
        if win32process.GetWindowThreadProcessId(h)[1] == pid and win32gui.GetClassName(h) == "swWelcomeScreen":
            win32gui.PostMessage(h, win32con.WM_CLOSE, 0, 0)
            hit.append(h)
        return True

    win32gui.EnumWindows(find, None)
    if hit:
        _WELCOME_CLOSED.add(pid)
    return len(hit)


def settle_welcome(pid, young_s=60, wait_s=15):
    """Close this PID's Welcome screen before work that it would hold, and return only once it is gone.

    On joey-vm (2026-11-15 and 2026-12-04) the Welcome screen came up a second or more after launch() had returned, in
    the same second a first STEP import began: the import sat behind it, and closing it while the import ran brought
    "An unsupported operation was attempted" and then a crash. Measuring wait_s from process create_time failed on cold
    boots where launch() itself took 19 s (> wait_s), leaving 0 s of wait right after launch returned. We now measure
    wait_s from when launch() finished (_READY_AT[pid]), or up to wait_s while the process is under young_s old, and
    skip waiting once this PID's Welcome screen has already been closed. Returns how many it closed.
    """
    now = time.time()
    if pid in _WELCOME_CLOSED:
        deadline = now
    elif pid in _READY_AT:
        deadline = now + max(0.0, wait_s - (now - _READY_AT[pid]))
    else:
        try:
            age = now - psutil.Process(pid).create_time()
        except psutil.Error:
            age = young_s
        deadline = now + (min(wait_s, max(0.0, young_s - age)) if age < young_s else 0.0)
    closed = 0
    while True:
        n = close_welcome(pid)
        closed += n
        if n:
            gone = time.time() + 10
            while time.time() < gone and _has_welcome(pid):
                time.sleep(0.25)
            if _has_welcome(pid):
                _WELCOME_CLOSED.discard(pid)
                raise RuntimeError(
                    f"SolidWorks PID {pid}: Welcome screen did not close within 10 s; refusing to proceed"
                )
            time.sleep(1)
            return closed
        if time.time() >= deadline:
            if _has_welcome(pid):
                _WELCOME_CLOSED.discard(pid)
                raise RuntimeError(
                    f"SolidWorks PID {pid}: Welcome screen still open after {wait_s} s; refusing to proceed"
                )
            return closed
        time.sleep(0.25)


def _has_welcome(pid):
    found = []

    def find(h, _):
        if win32process.GetWindowThreadProcessId(h)[1] == pid and win32gui.GetClassName(h) == "swWelcomeScreen":
            found.append(h)
        return True

    win32gui.EnumWindows(find, None)
    return bool(found)


def windows(pid):
    """This PID's top-level windows that say something: [(class, title, visible, enabled, [texts inside a dialog])].

    Looks, never touches. A disabled main window means a modal dialog holds the instance; a "#32770" row is a dialog,
    and its texts are what it asks.
    """
    rows = []

    def find(h, _):
        try:
            if win32process.GetWindowThreadProcessId(h)[1] != pid:
                return True
            cls, title = win32gui.GetClassName(h), win32gui.GetWindowText(h)
            texts = []
            if cls == "#32770":
                win32gui.EnumChildWindows(h, lambda c, _: texts.append(win32gui.GetWindowText(c)) or True, None)
            if cls in ("IME", "MSCTFIME UI", "NVOpenGLPbuffer") or title == "hotWnd":
                return True  # present in every instance, and say nothing
            if title or cls in ("#32770", "swWelcomeScreen"):
                rows.append((cls, title, bool(win32gui.IsWindowVisible(h)), bool(win32gui.IsWindowEnabled(h)), [t for t in texts if t]))
        except win32gui.error:
            pass  # a window destroyed between the listing and the look
        return True

    win32gui.EnumWindows(find, None)
    return rows


ADDIN_PROMPT_YES = "&Yes, continue to load "  # then the add-in's name: SOLIDWORKS Simulation, 3DEXPERIENCE Marketplace, ...


def _answer_addin_prompt(pid):
    """Press Yes on this PID's "continue to load <add-in>?" prompt. Returns the add-in's name, or "".

    SolidWorks asks it when the last run stopped while loading that add-in. Seen for Simulation on holly-pc
    (2026-11-15), when Simulation was loaded seconds after another instance of the same user had loaded it or started
    up, and again in the next instance while one sat at the prompt or had been killed there. Seen for CAM 2026 at
    startup on joey-vm (2026-11-15), after an instance crashed 18 s into its start (access violation in CWAPIu.DLL);
    a start that fails at it and is killed leaves the marker set, so it chains to the next start. On 2026-11-15 evening the
    same prompt came for "3DEXPERIENCE Marketplace", whose name does not start with SOLIDWORKS, and held 26 starts. The instance waits
    at it, hidden, for ever; Yes lets it carry on. Never No: that disables the add-in for later starts too. Only that
    prompt, only in this PID.
    """
    hit = []

    def find(h, _):
        try:
            if win32process.GetWindowThreadProcessId(h)[1] != pid or win32gui.GetClassName(h) != "#32770":
                return True
            kids = []
            win32gui.EnumChildWindows(h, lambda c, _: kids.append(c) or True, None)
            for c in kids:
                text = win32gui.GetWindowText(c)
                if text.startswith(ADDIN_PROMPT_YES):
                    win32gui.PostMessage(c, win32con.BM_CLICK, 0, 0)
                    hit.append(text[len(ADDIN_PROMPT_YES):])
        except win32gui.error:
            pass  # a window destroyed between the listing and the look
        return True

    win32gui.EnumWindows(find, None)
    return hit[0] if hit else ""


def _say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def _holds_solve_lock(path=None):
    """A sentence if this process or one of its parents holds the large-solve lock (rule 6), else ''. The lock is left
    alone: released, a second large solve would start beside an instance that goes on the moment its dialog is answered."""
    try:
        with open(path or SOLVE_LOCK) as f:
            lines = f.read().splitlines()
        pid = int(lines[1])
        me = psutil.Process()
        if pid == me.pid or any(a.pid == pid for a in me.parents()):
            return f"this script holds the large-solve lock {path or SOLVE_LOCK} ({lines[0]}): every other large solve waits behind it"
    except (OSError, IndexError, ValueError, psutil.Error):
        pass
    return ""


class _ProgressMonitor:
    """Shared one-shot sys.monitoring (Python 3.12+) progress detector for stall_watch.

    Arms local events only on the watched thread's currently sampled innermost code object and
    clears them via set_local_events(tool_id, code, 0) on the first event when no other watched
    thread relies on that code object. Never calls sys.monitoring.restart_events(), so other
    monitoring tools in the process keep their DISABLE states untouched. Tracks code objects by
    object identity (id(code) + weakref) so distinct code objects that compare equal never collide.
    """

    _EVENT_NAMES = ("PY_START", "PY_RESUME", "PY_RETURN", "PY_YIELD", "CALL", "LINE", "JUMP")

    def __init__(self):
        self._lock = threading.RLock()
        self._tool_id = None
        self._ev_mask = 0
        self._watches = {}  # tid -> frozenset[stall_watch] (copy-on-write for lock-free reads)
        self._codes = {}  # id(code) -> (weakref.ref(code, cleanup), set[stall_watch])

    def _ensure_tool_locked(self):
        mon = getattr(sys, "monitoring", None)
        if mon is None:
            return None
        if self._tool_id is not None:
            return self._tool_id
        evs = [getattr(mon.events, name) for name in self._EVENT_NAMES if hasattr(mon.events, name)]
        if not evs:
            return None
        tool_id = None
        for candidate in (4, 3, 2, 1, 5, 0):
            if mon.get_tool(candidate) is not None:
                continue
            try:
                mon.use_tool_id(candidate, "cad_stall_watch")
                tool_id = candidate
                break
            except ValueError:
                continue
        if tool_id is None:
            return None
        mask = 0
        for ev in evs:
            mask |= ev
            mon.register_callback(tool_id, ev, self._on_event)
        self._tool_id = tool_id
        self._ev_mask = mask
        return tool_id

    def _drop_watch_from_code_locked(self, watch, code_id):
        if code_id is None:
            return
        entry = self._codes.get(code_id)
        if entry is None:
            return
        ref, holders = entry
        holders.discard(watch)
        if not holders:
            self._codes.pop(code_id, None)
            code = ref()
            mon = getattr(sys, "monitoring", None)
            if code is not None and mon is not None and self._tool_id is not None:
                try:
                    mon.set_local_events(self._tool_id, code, 0)
                except (ValueError, RuntimeError):
                    pass

    def _on_code_gc(self, code_id, ref):
        with self._lock:
            entry = self._codes.get(code_id)
            if entry is not None and entry[0] is ref:
                self._codes.pop(code_id, None)

    def _on_event(self, code, offset, *rest):
        tid = threading.get_ident()
        watches = self._watches.get(tid)
        if not watches:
            return None
        for w in watches:
            w._progress_seq += 1
        # Disarm this exact code object only when every watch relying on it belongs to `tid`.
        # Non-blocking acquire avoids any deadlock risk with concurrent arm()/unregister() calls.
        if self._lock.acquire(blocking=False):
            try:
                tool_id = self._tool_id
                code_id = id(code)
                entry = self._codes.get(code_id)
                if tool_id is not None and entry is not None:
                    ref, holders = entry
                    if ref() is code and holders and all(getattr(w, "tid", None) == tid for w in holders):
                        for w in list(holders):
                            if w._armed_code_id == code_id:
                                w._armed_code_id = None
                        self._codes.pop(code_id, None)
                        try:
                            sys.monitoring.set_local_events(tool_id, code, 0)
                        except (ValueError, RuntimeError):
                            pass
            finally:
                self._lock.release()
        return None

    def register(self, watch):
        tid = getattr(watch, "tid", None)
        if tid is None:
            return
        with self._lock:
            if self._ensure_tool_locked() is None:
                return
            self._watches = {
                **self._watches,
                tid: self._watches.get(tid, frozenset()) | {watch},
            }

    def arm(self, watch, code):
        if code is None or getattr(watch, "tid", None) is None:
            return
        code_id = id(code)
        with self._lock:
            tool_id = self._tool_id
            if tool_id is None:
                return
            old_id = watch._armed_code_id
            if old_id is not None and old_id != code_id:
                self._drop_watch_from_code_locked(watch, old_id)
            entry = self._codes.get(code_id)
            if entry is None or entry[0]() is not code:
                ref = weakref.ref(code, lambda r, cid=code_id: self._on_code_gc(cid, r))
                holders = set()
                self._codes[code_id] = (ref, holders)
            else:
                _, holders = entry
            holders.add(watch)
            watch._armed_code_id = code_id
            try:
                sys.monitoring.set_local_events(tool_id, code, self._ev_mask)
            except (ValueError, RuntimeError):
                pass

    def unregister(self, watch):
        tid = getattr(watch, "tid", None)
        with self._lock:
            if tid is not None and tid in self._watches:
                remaining = self._watches[tid] - {watch}
                new_watches = dict(self._watches)
                if remaining:
                    new_watches[tid] = remaining
                else:
                    new_watches.pop(tid, None)
                self._watches = new_watches
            old_id = watch._armed_code_id
            watch._armed_code_id = None
            self._drop_watch_from_code_locked(watch, old_id)
            mon = getattr(sys, "monitoring", None)
            tool_id = self._tool_id
            if not self._watches and mon is not None and tool_id is not None:
                for ref, _holders in list(self._codes.values()):
                    c = ref()
                    if c is not None:
                        try:
                            mon.set_local_events(tool_id, c, 0)
                        except (ValueError, RuntimeError):
                            pass
                self._codes.clear()
                for name in self._EVENT_NAMES:
                    ev = getattr(mon.events, name, None)
                    if ev is not None:
                        try:
                            mon.register_callback(tool_id, ev, None)
                        except (ValueError, RuntimeError):
                            pass
                try:
                    mon.free_tool_id(tool_id)
                except (ValueError, RuntimeError):
                    pass
                self._tool_id = None
                self._ev_mask = 0


_PROGRESS_MONITOR = _ProgressMonitor()
_EXIT_PUBLISH_WAIT_S = 0.25  # bounded wait in __exit__ so normal writes finish without hanging on blocked I/O


class stall_watch:  # noqa: N801 - reads as a verb at the call site
    """with stall_watch(pid, folder): write a report when this thread makes no progress while SolidWorks sits idle.

    A COM call has no timeout: when a hidden dialog holds the instance the script waits for ever and says nothing
    (the Welcome dialog under a first STEP import, 2026-11-15, found only by hand). The watch looks every few seconds at
    the processor time this script has used, the SolidWorks instance's CPU time, and whether the watched thread's call
    stack has moved; when the script has used under 2% processor time, SolidWorks has used under a tenth of a core, and
    the watched thread stayed at the same call stack for stall_s seconds, is not
    standing in a wait of its own (a sleep() loop, a child process, an event), and the instance is neither solving nor using a core (a long mesh
    or rebuild does), it writes stall_<pid>_<time>.txt into folder: where the script stands, the
    instance's windows and dialog texts, and the end of its hidden-window log. One report per stall, one log line, and
    one line in the claims folder's runs.log (outcome "STALLED ..."), so that pc/sw_watch.py finds it even when
    the job is later killed and never writes its own line. It stops nothing and changes nothing: ending a stuck instance
    stays with its owner (playbook/01-session.md). swkit.job() runs one for its instance and
    session() one for the script that holds an instance through it; stall_s=0 turns it off.

    180 s: the hang it was written for never returns, the slowest call seen to sit idle and still come back is a
    launch behind a busy instance (150 s, before the job has an instance to watch), and every long call that is
    working (mesh, rebuild, solve, reading results) shows a solver process or a busy core and is passed over.
    It costs the script nothing: a first version counted calls through sys.setprofile and made Python-heavy code six
    times slower (measured 2026-11-15).
    """

    def __init__(self, pid, folder, stall_s=STALL_S, poll=5.0, exit_wait_s=_EXIT_PUBLISH_WAIT_S):
        self.pid, self.folder, self.stall_s, self.poll = pid, Path(folder), stall_s, poll
        self._exit_wait_s = max(0.0, float(exit_wait_s))
        self.reports, self._stop = [], None
        self._owner = None
        self._publish_lock = threading.RLock()
        self._exited = False
        self._report_baseline = None
        self._last_report_state = None
        self._progress_seq = 0
        self._armed_code_id = None

    def __enter__(self):
        if not self.stall_s:
            return self
        self._owner = threading.current_thread()
        self.tid = self._owner.ident
        self._stop = threading.Event()
        self._exited = False
        threading.Thread(target=self._run, daemon=True).start()
        return self

    def __exit__(self, *exc):
        if self._stop is not None:
            self._stop.set()
        acquired = self._publish_lock.acquire(timeout=self._exit_wait_s)
        try:
            self._exited = True
        finally:
            if acquired:
                self._publish_lock.release()

    def _owner_alive(self):
        """True while the original watched thread is still alive (guards against thread-ID reuse)."""
        return self._owner is None or self._owner.is_alive()

    def _stopped_or_dead(self):
        """True once __exit__() has been requested or the original watched thread has exited."""
        return (self._stop is not None and self._stop.is_set()) or not self._owner_alive()

    def _script_cpu(self):
        """Script's processor time: the process's less this thread's, or a report would read as progress."""
        return time.process_time() - time.thread_time()

    def _arm_progress_probe(self):
        """Arm the one-shot sys.monitoring probe on the watched thread's current innermost code object."""
        tid = getattr(self, "tid", None)
        if tid is None or tid == threading.get_ident():
            return
        frame = self._owner_frame()
        if frame is None:
            return
        code = frame.f_code
        del frame
        _PROGRESS_MONITOR.arm(self, code)

    def _owner_frame(self):
        """Current frame of the original watched thread, or None if the owner has exited.

        Checks owner liveness both before and after sys._current_frames() so an owner exit during lookup
        cannot attribute a replacement thread's frame to this watch.
        """
        if not self._owner_alive():
            return None
        frame = sys._current_frames().get(self.tid)
        if not self._owner_alive():
            return None
        return frame

    def _sw_cpu(self):
        """Cumulative user+system CPU seconds of the watched SolidWorks process, or None if unavailable."""
        try:
            t = psutil.Process(self.pid).cpu_times()
            return float(t.user) + float(t.system)
        except psutil.Error:
            return None

    def _where(self):
        """(the watched thread's stack, the innermost line of it that is the script's own: file:line text)."""
        frame = self._owner_frame()
        stack = traceback.extract_stack(frame) if frame is not None else []
        lib = os.path.dirname(os.__file__)  # the standard library; win32com is in a site-packages
        own = [f for f in stack if not f.filename.startswith((lib, "<")) and "site-packages" not in f.filename] or stack
        return stack, (f"{Path(own[-1].filename).name}:{own[-1].lineno} {own[-1].line}" if own else "?")

    def _waiting_on_purpose(self):
        """True when the watched thread stands in a wait of the script's own making and not in a call into SolidWorks:
        its innermost frame is inside the standard library (subprocess, threading, queue, socket: a child process, an
        event, a lock) or is a line that calls sleep(. A COM call's innermost frame is win32com's, in site-packages."""
        frame = self._owner_frame()
        stack = traceback.extract_stack(frame) if frame is not None else []
        if not stack:
            return False
        lib, inner = os.path.dirname(os.__file__), stack[-1]
        if inner.filename.startswith(lib) and "site-packages" not in inner.filename:
            return True
        return "sleep(" in (inner.line or "")

    def _working(self):
        """True while the instance is solving or using more than a tenth of a core: slow, not stuck."""
        try:
            return _solving(self.pid) or psutil.Process(self.pid).cpu_percent(interval=1.0) > 10.0
        except psutil.Error:
            return False

    def _stack_sig(self):
        """Compact identity of the watched thread's call stack, or None if the thread is gone.

        Stores only primitive values (no frame or code references) so polling never pins stack frames.
        """
        frame = self._owner_frame()
        if frame is None:
            return None
        sig = []
        while frame is not None:
            code = frame.f_code
            sig.append((id(frame), id(code), code.co_filename, code.co_firstlineno, frame.f_lasti))
            frame = frame.f_back
        return tuple(sig)

    def _sample_progress(self, seen, at, seen_sw, last_sig, last_seq, *, check_solving=False):
        """Sample script CPU, SolidWorks CPU, solver children, call stack, and one-shot probe progress.

        Returns (progressed, sig, now, new_seen, new_sw_cpu, seq).
        """
        now = time.monotonic()
        used = self._script_cpu() - seen
        elapsed = max(0.0, now - at)
        new_seen = seen + used
        busy = used > 0.02 * elapsed
        sw_now = self._sw_cpu()
        sw_busy = (
            sw_now is not None
            and seen_sw is not None
            and (sw_now - seen_sw) > 0.10 * elapsed
        )
        solving = check_solving and _solving(self.pid)
        sig = self._stack_sig()
        seq = self._progress_seq
        progressed = (sig is None) or busy or sw_busy or solving or (seq != last_seq) or (sig != last_sig)
        return progressed, sig, now, new_seen, sw_now, seq

    def _run(self):
        tid = getattr(self, "tid", None)
        use_probe = tid is not None and tid != threading.get_ident()
        if use_probe:
            _PROGRESS_MONITOR.register(self)
        try:
            now = time.monotonic()
            seen, at, since, told = self._script_cpu(), now, now, False
            last_sig = self._stack_sig()
            seen_sw = self._sw_cpu()
            last_seq = self._progress_seq
            if use_probe:
                self._arm_progress_probe()
            while not self._stop.wait(self.poll):
                try:
                    if not self._owner_alive():
                        break
                    progressed, sig, now, seen, seen_sw, seq = self._sample_progress(
                        seen, at, seen_sw, last_sig, last_seq
                    )
                    at = now
                    if sig is None:
                        last_sig, last_seq, since, told = None, seq, now, False
                        continue
                    if progressed:  # the script or SolidWorks is making progress
                        last_sig, last_seq, since, told = sig, seq, now, False
                        if use_probe:
                            self._arm_progress_probe()
                        continue
                    if use_probe and self._armed_code_id is None:
                        self._arm_progress_probe()
                    idle = now - since
                    if idle < self.stall_s or told:
                        continue
                    if self._waiting_on_purpose() or self._working():  # waiting on purpose, or SolidWorks is at work
                        since = time.monotonic()
                        seen, at, seen_sw, last_seq = self._script_cpu(), since, self._sw_cpu(), self._progress_seq
                        if use_probe:
                            self._arm_progress_probe()
                        continue
                    if self._stopped_or_dead():
                        break
                    # _working() samples CPU for 1 s: re-check CPU, solver children, stack, probe, and stop before reporting
                    progressed, sig_after, now_after, seen, seen_sw, seq_after = self._sample_progress(
                        seen, at, seen_sw, last_sig, last_seq, check_solving=True
                    )
                    at = now_after
                    if self._stopped_or_dead():
                        break
                    if progressed:
                        last_sig, last_seq, since, told = sig_after, seq_after, now_after, False
                        if use_probe:
                            self._arm_progress_probe()
                        continue
                    self._report_baseline = (seen, at, seen_sw, last_sig, last_seq)
                    self._last_report_state = None
                    try:
                        reported = self._report(idle)
                    finally:
                        self._report_baseline = None
                    if self._last_report_state is not None:
                        last_sig, at, seen, seen_sw, last_seq = self._last_report_state
                        self._last_report_state = None
                    if reported is False:
                        if self._stopped_or_dead():
                            break
                        since, told = at, False
                        if use_probe:
                            self._arm_progress_probe()
                        continue
                    told = True
                except Exception as ex:      # noqa: BLE001 - the watch must never be what breaks a job
                    _say(f'stall watch: {str(ex)[:120]}')
        finally:
            if use_probe:
                _PROGRESS_MONITOR.unregister(self)

    def _report(self, idle):
        if self._stopped_or_dead() or self._exited:
            return False
        baseline = self._report_baseline
        if baseline is None:
            baseline = (self._script_cpu(), time.monotonic(), self._sw_cpu(), self._stack_sig(), self._progress_seq)
        stack, where = self._where()
        wins = windows(self.pid)
        ans = answers(self.pid)
        try:
            with open(hider_log(self.pid), encoding='utf8') as f:
                hidden = f.read().splitlines()[-30:]
        except OSError:
            hidden = ['(no hidden-window log)']
        held = _holds_solve_lock()
        if self._stopped_or_dead() or self._exited:
            return False
        progressed, sig_after, now_after, seen_after, sw_after, seq_after = self._sample_progress(
            *baseline, check_solving=True
        )
        self._last_report_state = (sig_after, now_after, seen_after, sw_after, seq_after)
        if self._stopped_or_dead() or self._exited or progressed:
            return False
        path = self.folder / f'stall_{self.pid}_{time.strftime("%Y%m%d_%H%M%S")}.txt'
        text = '\n'.join(
            [f'{time.strftime("%Y-%m-%d %H:%M:%S %z")}  no progress for {idle:.0f} s at {where}',
             f'script: {" ".join(sys.argv)}',
             f'SolidWorks pid {self.pid}: answers {ans}, not solving, under a tenth of a core',
             held or 'this script does not hold the large-solve lock',
             '', 'windows (class | title | visible | enabled | dialog texts):']
            + [f'  {c} | {t} | {v} | {e} | {k}' for c, t, v, e, k in wins]
            + ['', 'hidden-window log, newest last:'] + ['  ' + h for h in hidden]
            + ['', 'where the script stands:'] + [ln.rstrip() for ln in traceback.format_list(stack)])
        dialogs = [(t, k) for c, t, _v, _e, k in wins if c == '#32770'] or 'none listed'
        disabled = any(not e for c, _t, _v, e, _k in wins if c.startswith('Afx:'))
        runs_ts = time.strftime('%Y-%m-%d %H:%M:%S %z', time.localtime(time.time() - idle))
        try:
            claims = Path(_claims().claims_dir())
        except Exception:    # noqa: BLE001 - a missing claims helper must not block report writing
            claims = None
        with self._publish_lock:
            if self._stopped_or_dead() or self._exited:
                return False
            progressed, sig_pub, now_pub, seen_pub, sw_pub, seq_pub = self._sample_progress(
                *baseline, check_solving=True
            )
            self._last_report_state = (sig_pub, now_pub, seen_pub, sw_pub, seq_pub)
            if self._stopped_or_dead() or self._exited or progressed:
                return False
            try:
                path.write_text(text + '\n', encoding='utf-8')
            except OSError as ex:
                path = f'(not written: {ex})'
            if self._exited:
                return False
            self.reports.append(str(path))
            if claims is not None:
                try:                 # a job's five fields and the folder it ran in, where session() writes its runs
                    claims.mkdir(parents=True, exist_ok=True)
                    with open(claims / 'runs.log', 'a', encoding='utf-8') as f:
                        f.write('\t'.join([runs_ts, f'{idle:.0f} s',
                                           ' '.join(Path(a).name for a in sys.argv) or '-', f'pid {self.pid}',
                                           ' '.join(f'STALLED at {where}{"; HOLDS THE SOLVE LOCK" if held else ""}; report {path}'.split())[:300], os.getcwd()]) + '\n')
                except Exception:    # noqa: BLE001 - the report file is written; a log line must not be what fails
                    pass
            if self._exited:
                return False
            _say(f'STALLED {idle:.0f} s at {where}; SolidWorks pid {self.pid} is idle'
                 + (', its main window disabled (a modal dialog holds it)' if disabled else '') + (f'; {held}' if held else '')
                 + f'; dialogs: {dialogs}; report: {path}')
            return True


def _clear_journal_prompt(pid):
    """A third SolidWorks process stops at a modal 'journal file could not be created' prompt. Click OK on it.

    Only that exact prompt, only in this PID. That instance has no Auto Recover, so save after each step.
    """
    tops = []

    def find(h, _):
        if win32process.GetWindowThreadProcessId(h)[1] == pid and win32gui.GetClassName(h) == "#32770":
            tops.append(h)
        return True

    win32gui.EnumWindows(find, None)
    for h in tops:
        kids = []
        win32gui.EnumChildWindows(h, lambda c, _: kids.append(c) or True, None)  # noqa: B023 - called before the loop moves on
        texts = {win32gui.GetWindowText(c): c for c in kids}
        if any("journal file could not be created" in s for s in texts) and "OK" in texts:
            win32gui.PostMessage(texts["OK"], win32con.BM_CLICK, 0, 0)
            return True
    return False


def hide_windows(pid):
    """Hide every visible top-level window of this PID. Works while COM is blocked by a solve. Returns what it hid."""
    hid = []

    def find(h, _):
        if win32process.GetWindowThreadProcessId(h)[1] == pid and win32gui.IsWindowVisible(h):
            win32gui.ShowWindow(h, win32con.SW_HIDE)
            hid.append((win32gui.GetClassName(h), win32gui.GetWindowText(h)))
        return True

    win32gui.EnumWindows(find, None)
    return hid


def minimize_windows(pid):
    """Fallback for anything that will not run hidden: minimize this PID's windows without taking focus."""
    hid = []

    def find(h, _):
        if win32process.GetWindowThreadProcessId(h)[1] == pid and win32gui.IsWindowVisible(h):
            win32gui.ShowWindow(h, win32con.SW_SHOWMINNOACTIVE)
            hid.append((win32gui.GetClassName(h), win32gui.GetWindowText(h)))
        return True

    win32gui.EnumWindows(find, None)
    return hid


def hider_log(pid):
    return os.path.join(tempfile.gettempdir(), f"sw_hidden_{pid}.log")


def _watch_hidden(pid):
    """Hide windows of this PID and its child processes the moment they show, and hand focus back if one takes it.

    Runs on window events rather than polling, so a window has no time to paint. Child processes matter:
    sldexitapp.exe opens the SOLIDWORKS Error Report after an exit. Anything hidden is logged, because a hidden
    modal dialog blocks the instance.
    """
    user = ctypes.windll.user32
    ours = {pid: _started(pid)}  # pid to start time, because Windows reuses pids
    state = {"prev": None}
    seen = set()

    def live(p):
        return p in ours and ours[p] is not None and ours[p] == _started(p)

    foreign = {}  # pid to start time of processes already judged not ours: a process's ancestry never changes

    def is_ours(p):
        if live(p):
            return True
        try:
            q = psutil.Process(p)
            born = q.create_time()
            if foreign.get(p) == born:
                return False
            name = q.name().lower()
            crash = name == "sldexitapp.exe" and f"/SWPID={pid}" in " ".join(q.cmdline()).upper()
            if crash or _descends(q) or (name == "star.exe" and _our_solver(q)):
                ours[p] = born
                return True
            if name != "sldexitapp.exe":  # a crash report names its PID on the command line, not by ancestry
                foreign[p] = born
        except psutil.Error:
            pass
        return False

    def _descends(q):
        # Any ancestor, not only the direct parent: the solver (Simulation\star.exe) can sit below a helper process,
        # and a window shown in the first 2 s of a child's life would otherwise beat the sweep.
        try:
            return any(live(a.pid) for a in q.parents())
        except psutil.Error:
            return False

    def _our_solver(q):
        # star.exe whose parent chain is broken (helper already gone): ours if it started after this instance and no
        # other SolidWorks is an ancestor, so another session's solver window is never touched.
        try:
            if os.path.normcase(os.path.dirname(q.exe())) != SIM_DIR or q.create_time() < ours[pid]:
                return False
            return not any(a.name().lower() == "sldworks.exe" for a in q.parents())
        except (psutil.Error, KeyError, TypeError):
            return False

    def log(h, took):
        item = (win32gui.GetClassName(h), win32gui.GetWindowText(h))
        if item not in seen or took:
            seen.add(item)
            with open(hider_log(pid), "a", encoding="utf8") as f:
                f.write(f"{time.strftime('%H:%M:%S')} {item[0]} | {item[1]}{' | HAD FOCUS' if took else ''}\n")

    def event(_hook, ev, h, obj, child, _thread, _time):
        try:
            if obj != 0 or child != 0 or not h or user.GetAncestor(h, 2) != h:
                return
            p = win32process.GetWindowThreadProcessId(h)[1]
            if not is_ours(p):
                if ev == 3:
                    state["prev"] = h
                return
            if win32gui.IsWindowVisible(h):
                win32gui.ShowWindow(h, win32con.SW_HIDE)
            log(h, ev == 3)
            if ev == 3 and state["prev"] and win32gui.IsWindow(state["prev"]):
                user.SwitchToThisWindow(state["prev"], True)
        except Exception:  # noqa: BLE001, S110 - an exception must never escape a Windows event hook
            pass

    proc = ctypes.WINFUNCTYPE(None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG, wt.DWORD, wt.DWORD)(event)
    user.SetWinEventHook.restype = wt.HANDLE
    user.SetWinEventHook(0x8002, 0x8002, 0, proc, 0, 0, 0)  # EVENT_OBJECT_SHOW
    user.SetWinEventHook(3, 3, 0, proc, 0, 0, 0)  # EVENT_SYSTEM_FOREGROUND
    fore = win32gui.GetForegroundWindow()
    if fore and win32process.GetWindowThreadProcessId(fore)[1] not in ours:
        state["prev"] = fore
    msg = wt.MSG()
    sweep = 0
    gone = None
    muted = set()
    while True:
        user.MsgWaitForMultipleObjectsEx(0, None, 250, 0x04FF, 0)
        while user.PeekMessageW(ctypes.byref(msg), 0, 0, 0, 1):
            user.TranslateMessage(ctypes.byref(msg))
            user.DispatchMessageW(ctypes.byref(msg))
        # Sound: mute this instance's own audio sessions as they appear. Windows saves an app's mute by exe path, so
        # close() raises the unmute flag first and the sessions end unmuted; Joey's own SolidWorks never inherits it.
        if not os.path.exists(unmute_flag(pid)):
            hit = _mute([q for q in ours if live(q)], True)
            if hit:
                muted.update(hit)
                with open(hider_log(pid), "a", encoding="utf8") as f:
                    f.write(f"{time.strftime('%H:%M:%S')} MUTED audio of {sorted(set(hit))}\n")
        elif muted:
            _mute(list(muted), False)
            muted.clear()
        if time.time() - sweep > 2:
            sweep = time.time()
            alive = [q for q in ours if live(q)]
            for q in alive:
                try:
                    for c in psutil.Process(q).children(recursive=True):
                        ours.setdefault(c.pid, c.create_time())
                except psutil.Error:
                    pass
            for q in [q for q in ours if not live(q)]:
                del ours[q]
            alive = list(ours)
            # A crash report can appear after the instance has gone, so stay a minute longer.
            gone = (gone or time.time()) if not alive else None
            if gone and time.time() - gone > 60:
                try:
                    os.remove(unmute_flag(pid))
                except OSError:
                    pass
                return
            for q in alive:
                hide_windows(q)


def unmute_flag(pid):
    return os.path.join(tempfile.gettempdir(), f"sw_unmute_{pid}.flag")


def _mute(pids, on):
    """Mute or unmute the audio sessions of these PIDs only. Returns the PIDs changed; never raises."""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import sw_audio  # noqa: PLC0415 - Windows Core Audio through ctypes, loaded only where it is used

        return sw_audio.mute_pids(set(pids), on)
    except Exception:  # noqa: BLE001 - sound is a nicety: a Core Audio failure must never stop the hider or a close
        return []


def _started(pid):
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return None


def _start_hider(pid):
    """A separate process, so it keeps working while this one waits on a blocking COM call and after it exits."""
    exe = sys.executable
    w = exe.replace("python.exe", "pythonw.exe")
    subprocess.Popen(
        [w if os.path.exists(w) else exe, os.path.abspath(__file__), "--hide-watch", str(pid)],
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
        close_fds=True,
    )


def _attach_by_pid(pid):
    """Return the IDispatch registered in the ROT for this PID, or None."""
    rot = pythoncom.GetRunningObjectTable()
    ctx = pythoncom.CreateBindCtx(0)
    tag = f"SolidWorks_PID_{pid}".lower()
    for moniker in rot.EnumRunning():
        name = moniker.GetDisplayName(ctx, None).lower()
        if name.lstrip("!") == tag:
            return rot.GetObject(moniker).QueryInterface(pythoncom.IID_IDispatch)
    return None


class Instance:
    def __init__(self, pid, sw, owned=True):
        self.pid = pid
        self.sw = sw
        self.owned = owned
        self.no_auto_recover = False
        self.started = _started(pid)  # Windows reuses pids: only ever stop the process with this start time

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def hide(self):
        return hide_windows(self.pid)

    def minimize(self):
        return minimize_windows(self.pid)

    def rss_mb(self):
        return round(psutil.Process(self.pid).memory_info().rss / 1e6)

    def load_simulation(self):
        """Load the Simulation add-in in this instance. Returns its CosmosWorks object.

        The load takes the launch lock (it waits up to 300 s for it, then goes without), so that it does not run
        beside another instance's load or startup: on
        2026-11-15 a load that came seconds after another instance's load or startup stopped at a hidden "continue to
        load SOLIDWORKS Simulation?" prompt, four times, for up to half an hour. What exactly raises the prompt is not
        known (six deliberate overlaps did not), so while the load runs the prompt is also answered Yes in this PID;
        that is what released every real case.
        """
        add = None
        for prog in ("SldWorks.Simulation", "CosmosWorks.CosmosWorks"):  # already loaded: nothing to queue for
            try:
                add = self.sw.GetAddInObject(prog)
            except Exception:  # noqa: BLE001 - not loaded
                add = None
            if add is not None:
                return wc.dynamic.Dispatch(add.CosmosWorks._oleobj_)
        done = threading.Event()

        def answer():
            while not done.wait(1.0):
                addin = _answer_addin_prompt(self.pid)
                if addin:
                    _say(f"sw_instance: answered Yes to the 'continue to load {addin}' prompt in PID {self.pid}")

        threading.Thread(target=answer, daemon=True).start()
        try:
            try:
                lock = _LaunchLock(300, LOCK).__enter__()
            except RuntimeError:  # a launch queued behind a long solve holds the lock for as long: load without it
                _say(f"sw_instance: PID {self.pid} loads Simulation without the launch lock, held for over 300 s")
                return self._load_simulation()
            try:
                return self._load_simulation()
            finally:
                lock.__exit__()
        finally:
            done.set()

    def _load_simulation(self):
        add = None
        for prog in ("SldWorks.Simulation", "CosmosWorks.CosmosWorks"):
            try:
                add = self.sw.GetAddInObject(prog)
            except Exception:  # noqa: BLE001 - any failure means try the next name, then LoadAddIn
                add = None
            if add is not None:
                break
        if add is None:
            rc = self.sw.LoadAddIn(SIM_DLL)
            if rc != 0:
                raise RuntimeError(f"Simulation add-in did not load, LoadAddIn returned {rc}; 7 means a license error")
            add = self.sw.GetAddInObject("SldWorks.Simulation")
        if add is None:
            raise RuntimeError("Simulation add-in object not available")
        return wc.dynamic.Dispatch(add.CosmosWorks._oleobj_)

    def private_mb(self):
        """Committed memory. Recycle the instance when this grows: the working set (rss_mb) hides it."""
        return round(psutil.Process(self.pid).memory_info().private / 2**20)

    def answers(self):
        return answers(self.pid)

    def close(self, timeout=60, busy_wait=30):
        """Close this instance's documents and exit it. Only ever touches self.pid and what it started.

        Always returns within about busy_wait + 4 * timeout seconds: an instance that does not answer for
        `busy_wait` seconds (still solving, or half-closed) is force-stopped with its solver, not asked to exit.
        """
        if not self.owned:
            raise RuntimeError("this session does not own that instance")
        # Unmute this instance's sessions before it exits, so Windows saves SLDWORKS.exe as unmuted (see the hider).
        try:
            with open(unmute_flag(self.pid), "w"):
                pass
            time.sleep(0.6)  # the hider checks the flag every 250 ms
            kids = psutil.Process(self.pid).children(recursive=True) if _started(self.pid) == self.started else []
            _mute([self.pid] + [k.pid for k in kids], False)
        except (OSError, psutil.Error):
            pass
        try:
            kids = psutil.Process(self.pid).children(recursive=True) if _started(self.pid) == self.started else []
        except psutil.Error:
            kids = []

        def stop():
            kill_tree(self.pid, self.started)

        if self.sw is not None:
            # An instance that is not answering would hold ExitApp for ever, so it is never asked: it is stopped.
            if _wait_answers(self.pid, busy_wait):
                try:
                    # If a call is still out after `timeout`, the instance is stopped, which makes the call return.
                    if int(_deadline(timeout, stop, lambda: self.sw.GetProcessID)) != self.pid:
                        raise RuntimeError("handle does not match this instance's PID")
                    _deadline(timeout, stop, lambda: self.sw.CloseAllDocuments(True))
                    _deadline(timeout, stop, lambda: self.sw.ExitApp())
                except pythoncom.com_error:
                    pass  # crashed, hung or stopped above: the process cleanup below still runs
            self.sw = None
        pythoncom.CoFreeUnusedLibraries()
        if self.started is not None and _started(self.pid) == self.started:
            try:
                psutil.Process(self.pid).wait(timeout)
            except psutil.TimeoutExpired:
                pass  # ExitApp can leave a half-closed process with no documents and no Simulation license.
            except psutil.NoSuchProcess:
                pass
            stop()
        # What the instance started must not outlive it: a solver (cwanalysisproc, star) keeps its cores and memory
        # with nothing left to read the result, and sldexitapp.exe opens a visible Error Report.
        for p in kids + [q for q in psutil.process_iter(["name", "ppid"]) if q.info["ppid"] == self.pid]:
            try:
                if p.name().lower() in ("cwanalysisproc.exe", "star.exe", "sldexitapp.exe", "sldprocmon.exe"):
                    p.kill()
            except psutil.Error:
                pass
        # Last, so that while a slow CloseAllDocuments holds the instance it still reads as driven, not orphaned.
        _drop_owner(self.pid)


def temp_problem(environ):
    """Why SolidWorks would not start with this environment, or None. With TEMP or TMP unset, or naming a folder that
    does not exist, it stops at a box ("Environment variable 'temp' must be set to a temp directory") that nothing
    answers when it is hidden, and the launch waits out its whole timeout."""
    for name in ("TEMP", "TMP"):
        value = environ.get(name)
        if not value:
            return f"{name} is not set in this process: SolidWorks would stop at a box asking for a temp directory"
        if not os.path.isdir(value):
            return f"{name} names a folder that does not exist ({value}): SolidWorks would stop at a box"
    return None


def launch(timeout=300, visible=False, busy_wait=7200):
    """Start a new SolidWorks process and return an Instance attached to it by PID.

    Hidden by default, so it never stays on screen; a launch can still take focus briefly (RULES.md, Hidden by
    default). Pass visible=True only when someone needs to see it.

    Starts beside instances that are solving or busy. If the splash screen has to wait for one of them (RULES.md,
    Launching beside a busy instance), that wait is not counted against `timeout`, up to `busy_wait` seconds.
    Refuses only when another instance is half-closed, or has not answered for `timeout` seconds with nothing
    driving it.
    """
    if not os.path.exists(EXE):
        raise RuntimeError(f"SolidWorks not found at {EXE}")
    problem = temp_problem(os.environ)
    if problem:
        raise RuntimeError(problem)
    pythoncom.CoInitialize()
    with _LaunchLock(busy_wait + 2 * timeout):
        _retire_keeper()  # before the blocker check: a hung keeper would read as an orphan and refuse the launch
        _wait_for_blockers(timeout)
        _ensure_keeper(timeout, busy_wait)
        inst = _start(timeout, visible, busy_wait)
    _write_owner(inst.pid, inst.started)
    _note_instance(inst.pid, inst.started)
    return inst


class _WmiProc:
    """The two things _finish_launch asks of a Popen, for a process this one did not start as its child."""

    def __init__(self, pid):
        self.pid = pid
        self.returncode = None
        self._started = _started(pid)

    def poll(self):
        if _started(self.pid) == self._started and self._started is not None:
            return None
        self.returncode = -1
        return self.returncode

    def kill(self):
        kill_tree(self.pid, self._started)


def _start_outside_job():
    """Start SolidWorks hidden through WMI, so it is not a child of this process, or None if that fails.

    A child started the usual way joins this process's job object. Under pc/capped.py, or a tool that ends its
    whole process tree, that would end the keeper with the client that happened to start it.
    """
    try:
        wmi = wc.GetObject("winmgmts:")
        startup = wmi.Get("Win32_ProcessStartup").SpawnInstance_()
        startup.ShowWindow = win32con.SW_HIDE
        method = wmi.Get("Win32_Process")
        params = method.Methods_("Create").InParameters.SpawnInstance_()
        params.CommandLine = f'"{EXE}"'
        params.ProcessStartupInformation = startup
        out = method.ExecMethod_("Create", params)
        if int(out.ReturnValue) == 0 and out.ProcessId:
            return _WmiProc(int(out.ProcessId))
    except Exception:
        pass
    return None


def _start(timeout, visible, busy_wait, outside_job=False):
    """Start one SolidWorks process and wait for it. The caller holds the launch lock."""
    proc = _start_outside_job() if outside_job else None
    if proc is None:
        si = subprocess.STARTUPINFO()
        if not visible:
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = win32con.SW_HIDE
        proc = subprocess.Popen([EXE], startupinfo=si)
    started = _started(proc.pid)
    try:
        return _finish_launch(proc, timeout, visible, busy_wait)
    except BaseException:
        kill_tree(proc.pid, started)  # never leave a hidden instance, or its sldProcMon, behind
        proc.kill()
        raise


KEEPER_MAX_MB = 1500
KEEPER_NOTE = "keeper: idle instance that takes other launches' startup call; leave it running"


def _keeper_paths():
    """(switch file, state file) in the claims folder, so every worktree's copy of this module agrees on them."""
    d = str(_claims().claims_dir())
    return os.path.join(d, "keeper.on"), os.path.join(d, "keeper.state")


def keeper_pid():
    """PID of the running keeper instance, or None."""
    try:
        return _session_pid(_keeper_paths()[1])
    except Exception:
        return None


def keeper_due(switched_on, pid, answers_now, private_mb):
    """What launch() does about the keeper: "none" (leave things as they are), "start", or "restart" (end it, start another).

    The keeper has no client, so nothing else would ever restart one that hangs or grows.
    """
    if not switched_on:
        return "none"
    if pid is None:
        return "start"
    if not answers_now or private_mb > KEEPER_MAX_MB:
        return "restart"
    return "none"


def _retire_keeper():
    """End a keeper that does not answer or has grown too large. Never raises."""
    try:
        switch, _state = _keeper_paths()
        pid = keeper_pid()
        if pid is None or not os.path.exists(switch):
            return
        mb = round(psutil.Process(pid).memory_info().private / 2**20)
        # 90 s, not the 30 s an attach allows: under heavy paging an idle instance can be slow, and nothing drives it
        if keeper_due(True, pid, _wait_answers(pid, 90), mb) == "restart":
            print(f"sw_instance: replacing the keeper, PID {pid} ({mb} MB)", file=sys.stderr)
            kill_tree(pid, _started(pid))
            _drop_owner(pid)
    except Exception as e:
        print(f"sw_instance: keeper not checked ({e})", file=sys.stderr)


def _note_keeper(pid):
    c = _claims()
    if c.instance_note(c.claims_dir(), pid, _started(pid)) is None:
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        c.note_instance(c.claims_dir(), pid, _started(pid), repo, 0, KEEPER_NOTE, time.time())


def _ensure_keeper(timeout=300, busy_wait=7200):
    """Keep one idle, hidden SolidWorks running where the workstation asks for it (RULES.md, The keeper).

    A new SolidWorks waits at the splash screen until the oldest running instance answers. An instance that only ever
    idles answers at once, so once the keeper is the oldest no launch waits behind another session's mesh or result
    read-back. Called with the launch lock held. Never raises: a launch must not fail because the keeper did.
    """
    try:
        switch, state = _keeper_paths()
        pid = keeper_pid()
        if pid is not None:
            _note_keeper(pid)  # one adopted from a state file has no note yet
        if keeper_due(os.path.exists(switch), pid, True, 0) != "start":
            return
        older = [row[0] for row in status()]
        inst = _start(timeout, False, busy_wait, outside_job=True)
        with open(state, "w") as f:
            f.write(f"{inst.pid} {inst.started!r}")
        _note_keeper(inst.pid)
        inst.sw = None  # let go of it without closing: it outlives this process
        if older:
            print(f"sw_instance: keeper started as PID {inst.pid}; it only helps once the older instances "
                  f"{older} have exited", file=sys.stderr)
    except Exception as e:
        print(f"sw_instance: keeper not started ({e})", file=sys.stderr)


def keeper(switch_on):
    """Turn the workstation's keeper on (and start it) or off (and end it). `python sw_instance.py --keeper on|off`."""
    switch, state = _keeper_paths()
    if switch_on:
        os.makedirs(os.path.dirname(switch), exist_ok=True)
        open(switch, "a").close()
        pythoncom.CoInitialize()
        with _LaunchLock(7200):
            _retire_keeper()
            _ensure_keeper()
        return keeper_pid()
    with _LaunchLock(7200):  # not while another process is in its startup call into the keeper
        if os.path.exists(switch):
            os.remove(switch)
        pid = keeper_pid()
        if pid is not None:
            kill_tree(pid, _started(pid))
            _drop_owner(pid)
        if os.path.exists(state):
            os.remove(state)
    return None


def _wait_for_blockers(timeout):
    """Do not start beside an instance that will hold the new one at the splash screen for ever.

    A half-closed instance never answers again, so that raises at once with its PID: its owner must end it
    (end_session), or Joey must (taskkill /PID <pid> /T /F). An orphan (not answering, no solver, no live client)
    may still be finishing a call, so it gets `timeout` seconds. A solving or busy instance is healthy: the launch
    goes ahead beside it.
    """
    start = time.time()
    while True:
        others = _others()
        dead = _zombies(others)
        if dead:
            raise _zombie_error(dead)
        orphans = [pid for pid, what in others if what == "orphan"]
        if not orphans:
            return
        if time.time() - start > timeout:
            raise RuntimeError(
                f"SolidWorks PID {orphans} has not answered for {timeout} s and nothing is driving it (no solver, "
                "no live client), so a launch could wait at the splash screen for ever. Read its sw_hidden_<pid>.log; "
                f"its owner must end_session() it, or run: taskkill /PID {orphans[0]} /T /F"
            )
        time.sleep(5)


class _StartClock:
    """The startup time limit. It stops while another instance is solving or busy, because the new process then
    waits at the splash screen for that instance to answer (RULES.md, Launching beside a busy instance)."""

    def __init__(self, own_pid, timeout, busy_wait):
        self.own_pid = own_pid
        self.left = timeout
        self.end = time.time() + timeout + busy_wait
        self.last = time.time()
        self.looked = 0.0
        self.held_by = []

    def running(self):
        now = time.time()
        if now - self.looked > 10:  # looking costs up to 3 s for each instance that is not answering
            others = _others(self.own_pid)
            dead = _zombies(others)
            if dead:
                raise _zombie_error(dead)
            self.held_by = [pid for pid, what in others if what in ("solving", "busy")]
            self.looked = now = time.time()
        if not self.held_by:
            self.left -= now - self.last
        self.last = now
        return self.left > 0 and now < self.end

    def why(self):
        return f"; PID {self.held_by} was busy and may have held it at the splash screen" if self.held_by else ""


def _answer_launch_addin_prompt(pid):
    addin = _answer_addin_prompt(pid)
    if addin:
        _say(f"sw_instance: answered Yes to the 'continue to load {addin}' prompt while PID {pid} started")


def _finish_launch(proc, timeout, visible, busy_wait=0):
    """Attach to the process launch() just started and wait for it to finish starting."""
    pid = proc.pid
    if not visible:
        _start_hider(pid)
    clock = _StartClock(pid, timeout, busy_wait)
    disp = None
    journal = False
    while clock.running():
        if proc.poll() is not None:
            raise RuntimeError(f"SolidWorks exited during start, code {proc.returncode}")
        journal = _clear_journal_prompt(pid) or journal
        _answer_launch_addin_prompt(pid)
        try:
            disp = _attach_by_pid(pid)
        except pythoncom.com_error:
            disp = None
        if disp is not None:
            break
        time.sleep(1)
    if disp is None:
        raise RuntimeError(f"SolidWorks PID {pid} never registered in the ROT{clock.why()}")
    sw = wc.dynamic.Dispatch(disp)
    while clock.running():
        if proc.poll() is not None:
            raise RuntimeError(f"SolidWorks exited during start, code {proc.returncode}")
        journal = _clear_journal_prompt(pid) or journal
        _answer_launch_addin_prompt(pid)
        try:
            if sw.StartupProcessCompleted:
                break
        except (pythoncom.com_error, AttributeError):
            pass  # AttributeError: the add-in prompt held the instance before it could answer (joey-vm, 2026-11-15)
        time.sleep(1)
    else:
        raise RuntimeError(f"SolidWorks PID {pid} did not finish starting{clock.why()}")
    got = int(sw.GetProcessID)
    if got != pid:
        raise RuntimeError(f"attached to PID {got}, expected {pid}")
    sw.Visible = visible
    _READY_AT[pid] = time.time()
    _WELCOME_CLOSED.discard(pid)
    if not visible:
        sw.UserControl = False
        close_welcome(pid)
    inst = Instance(pid, sw)
    inst.no_auto_recover = journal
    return inst


def attach(pid, busy_wait=30):
    """Attach to an instance this session already launched, for example from an earlier script run.

    Raises NotAnswering, without touching it, if the instance does not answer within `busy_wait` seconds.
    """
    pythoncom.CoInitialize()
    # The first call into an instance that is not answering never returns, so check before making it.
    if not _wait_answers(pid, busy_wait):
        raise NotAnswering(
            f"SolidWorks PID {pid} is not answering (still solving, stuck behind a hidden dialog, or half-closed). "
            "Wait for the solve, or end_session() to stop it."
        )
    disp = _attach_by_pid(pid)
    if disp is None:
        raise RuntimeError(f"no SolidWorks PID {pid} in the ROT")
    sw = wc.dynamic.Dispatch(disp)
    got = int(sw.GetProcessID)
    if got != pid:
        raise RuntimeError(f"attached to PID {got}, expected {pid}")
    inst = Instance(pid, sw)
    _write_owner(pid, inst.started)  # this process drives it now: other sessions' launches read it as busy, not orphaned
    _note_instance(pid, inst.started)
    return inst


def _session_pid(state):
    """The PID in the state file if that exact process (same start time) is still SolidWorks, else None.

    The file holds "pid start_time", because Windows reuses pids: a bare pid could name another session's instance.
    """
    try:
        with open(state) as fh:
            pid_text, started = fh.read().split()
        pid = int(pid_text)
        proc = psutil.Process(pid)
        if proc.name().lower() == "sldworks.exe" and repr(proc.create_time()) == started:
            return pid
    except (OSError, ValueError, psutil.Error):
        pass
    return None


def _record_run(pid, t0):
    """Write this script run to runs.log in the claims folder when the script ends: start, seconds, script, pid, "ok" or
    the uncaught error, and the folder it ran in. swkit.job() writes such a line beside its script; scripts that hold
    an instance through session() wrote none, so pc/sw_watch.py could not see them fail (2026-11-15). Once per
    process. raise SystemExit('FAIL ...') is how most scripts fail, and no hook sees it: sys.monitoring does, on
    Python 3.12 and later; before that such an exit reads as ok. Never raises: a log line must not stop a script."""
    if getattr(_record_run, "on", False):
        return
    _record_run.on = True
    outcome, left, before = ["ok"], [None], sys.excepthook
    try:
        mon = getattr(sys, "monitoring", None)
        if mon is not None and mon.get_tool(mon.PROFILER_ID) is None:
            mon.use_tool_id(mon.PROFILER_ID, "sw_record_run")

            def raised(_code, _offset, exc):
                if isinstance(exc, SystemExit):
                    left[0] = exc.code

            def handled(_code, _offset, exc):
                if isinstance(exc, SystemExit):
                    left[0] = None  # the script caught it

            mon.register_callback(mon.PROFILER_ID, mon.events.RAISE, raised)
            mon.register_callback(mon.PROFILER_ID, mon.events.EXCEPTION_HANDLED, handled)
            mon.set_events(mon.PROFILER_ID, mon.events.RAISE | mon.events.EXCEPTION_HANDLED)
    except Exception:
        pass

    def hook(kind, err, tb):
        outcome[0] = " ".join(f"{kind.__name__}: {err}".split())[:300]
        before(kind, err, tb)

    def write():
        try:
            if outcome[0] == "ok" and left[0] not in (None, 0):
                outcome[0] = " ".join(f"SystemExit: {left[0]}".split())[:300]
            folder = _claims().claims_dir()
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "runs.log"), "a", encoding="utf-8") as f:
                f.write("\t".join([time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(t0)), f"{time.time() - t0:.0f} s",
                                   " ".join(os.path.basename(a) for a in sys.argv) or "-", f"pid {pid}", outcome[0],
                                   os.getcwd()]) + "\n")
        except Exception:
            pass

    sys.excepthook = hook
    atexit.register(write)


def _watch_session(pid):
    """Start the stall watch for a script that holds its instance through session(). Once per process; the reports go
    to the claims folder. Never raises."""
    if getattr(_watch_session, "on", False):
        return
    _watch_session.on = True
    try:
        folder = Path(_claims().claims_dir())
        folder.mkdir(parents=True, exist_ok=True)
        watch = stall_watch(pid, folder, float(os.environ.get("SW_STALL_S", STALL_S))).__enter__()
        atexit.register(watch.__exit__)
    except Exception:  # noqa: BLE001 - a watch must not stop a script
        pass


def session(state_file, visible=False):
    """Reuse this session's instance across script runs, keyed by a state file the session owns.

    `visible` applies only when a new instance is launched; an existing one keeps how it was started. The script is
    watched for a call that does not come back (stall_watch; SW_STALL_S=0 in the environment turns that off).
    """
    state, t0 = str(state_file), time.time()
    pid = _session_pid(state) if os.path.exists(state) else None
    if pid is not None:
        _record_run(pid, t0)
        inst = attach(pid)
        _watch_session(pid)
        return inst
    inst = launch(visible=visible)
    with open(state, "w") as f:
        f.write(f"{inst.pid} {inst.started!r}")
    _record_run(inst.pid, t0)
    _watch_session(inst.pid)
    return inst


def end_session(state_file, busy_wait=30):
    """Close this session's instance if it is running. Never starts one.

    Always ends it: an instance that does not answer within `busy_wait` seconds is force-stopped with its solver,
    and the state file is removed either way, so the next session() starts clean.
    """
    state = str(state_file)
    if os.path.exists(state):
        pid = _session_pid(state)
        if pid is not None:
            started = _started(pid)
            try:
                attach(pid, busy_wait).close()
            except (NotAnswering, RuntimeError, pythoncom.com_error):
                pass  # not answering, or gone from the ROT: it is still this session's, so stop it below
            kill_tree(pid, started)
            _drop_owner(pid)
        os.remove(state)


def _active_solver_pids():
    """PIDs of any running Simulation solver (cwanalysisproc.exe / star.exe) on this machine."""
    hits = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if (p.info.get("name") or "").lower() in SOLVERS:
                hits.append(f"{p.info['name']}:{p.info['pid']}")
        except psutil.Error:
            continue
    return hits


def _solve_lock_holder(path):
    """The lock file's text if its holder may still be running, else None. Lines: owner, pid, process start time, taken at.

    A lock is only ever taken over on proof that its holder has gone AND no Simulation solver is still running
    (guards against a killed Python client leaving cwanalysisproc.exe/star.exe active behind a dead PID).
    """
    try:
        with open(path) as f:
            text = f.read()
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return None
    lines = text.splitlines()
    try:
        pid, born = int(lines[1]), float(lines[2])
    except (IndexError, ValueError):
        if not text.strip():
            return None if age > 60 else "(being written)"
        pids = [int(n) for n in re.findall(r"\d+", text) if len(n) < 10]
        if not pids or any(_started(p) is not None for p in pids):
            return text
        solvers = _active_solver_pids()
        return f"{text.strip()} (orphaned solver still active: {', '.join(solvers)})" if solvers else None
    if _started(pid) == born:
        return text
    solvers = _active_solver_pids()
    return f"{text.strip()} (orphaned solver still active: {', '.join(solvers)})" if solvers else None


class big_solve:  # noqa: N801 - reads as a verb at the call site: `with big_solve("shoulder"):`
    """Hold the workstation's one large-solve slot for the length of a `with` block (RULES.md, rule 6).

        with big_solve("shoulder hub yaw"):
            study.RunAnalysis

    For a Simulation solve expected to need more than about 6 GB. Waits while another session holds it. The lock
    is a file created exclusively and removed on the way out; one whose holder process has gone is taken over.
    Two sessions that find the same dead lock at the same instant can both take it; the window is a few
    milliseconds and the cost is two large solves at once, which is what happened without the lock.
    """

    def __init__(self, owner, path=None, timeout=6 * 3600, poll=15):
        self.owner = str(owner)
        self.path = str(SOLVE_LOCK if path is None else path)
        self.timeout, self.poll = timeout, poll

    def __enter__(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        mutex_path = f"{self.path}.mutex"
        mine = f"{self.owner}\n{os.getpid()}\n{_started(os.getpid())!r}\n{time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n"
        end = time.time() + self.timeout
        while True:
            holder = None
            with _LaunchLock(timeout=min(30, max(5, self.timeout)), path=mutex_path, what="large-solve lock"):
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    holder = _solve_lock_holder(self.path)
                    if holder is None:
                        try:
                            os.remove(self.path)
                        except FileNotFoundError:
                            pass
                        except OSError:
                            holder = "a lock left behind that cannot be removed"
                        else:
                            try:
                                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                            except FileExistsError:
                                holder = _solve_lock_holder(self.path) or "(being written)"
                            else:
                                with os.fdopen(fd, "w") as f:
                                    f.write(mine)
                                self.mine = mine
                                return self
                else:
                    with os.fdopen(fd, "w") as f:
                        f.write(mine)
                    self.mine = mine
                    return self
            if time.time() > end:
                raise TimeoutError(f"large-solve lock {self.path} still held after {self.timeout} s by: {holder}") from None
            time.sleep(self.poll)

    def __exit__(self, *exc):
        mutex_path = f"{self.path}.mutex"
        try:
            with _LaunchLock(timeout=30, path=mutex_path, what="large-solve lock"):
                with open(self.path) as f:
                    ours = f.read() == self.mine
                if ours:
                    os.remove(self.path)
        except OSError:
            pass


NOTES = {
    "idle": "",
    "solving": "  solving",
    "busy": "  busy: a live client is driving it",
    "orphan": "  ORPHAN: not answering, no solver, no live client; launches wait for it, then refuse",
    "zombie": "  HALF-CLOSED: stalls every launch",
}

if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--hide-watch":
    _watch_hidden(int(sys.argv[2]))
elif __name__ == "__main__" and sys.argv[1:] == ["--status"]:
    print("    pid   age_s threads windows private_MB answers")
    for row in status():
        print("{:7d} {:7d} {:7d} {:7d} {:10d} {!s:>7}".format(*row) + NOTES[state(row)])
        if who(row[0]):
            print("        " + who(row[0]))
elif __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--keeper" and sys.argv[2] in ("on", "off", "status"):
    if sys.argv[2] != "status":
        keeper(sys.argv[2] == "on")
    print(f"keeper switch {'on' if os.path.exists(_keeper_paths()[0]) else 'off'}, PID {keeper_pid()}")
