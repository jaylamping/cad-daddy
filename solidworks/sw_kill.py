"""End SolidWorks processes on the CAD workstation, with the checks a bare taskkill lacks. RULES.md, Ending instances.

    python solidworks/sw_kill.py --list                 # every SolidWorks process and what --dead would end
    python solidworks/sw_kill.py --dead                 # end what can never finish: see below
    python solidworks/sw_kill.py <pid> [--force]        # end one instance and everything it started
    python solidworks/sw_kill.py --all --force          # end every SolidWorks process, the keeper included

`--dead` ends only what nobody is waiting for: a half-closed instance, an instance that has not answered with no solver
and no live client driving it, and solver or helper processes whose SolidWorks has gone. Any session may run it. It
watches each one before ending it, as launch() does: 20 s for a half-closed instance, because a process starting or in an
ordinary exit looks the same for a moment, and 300 s for an abandoned one, because a client this module has no record of
may be driving it through a mesh. So `--dead` can take five minutes.

Optional flags for automated cancel cleanup:
    --skip-live-owners   Never end a SolidWorks instance whose client or solver is alive (even if windows == 0).
    --job-id <id>        Record a `cad_cancel_cleanup_finished` telemetry event when paired with --logs-dir.
    --logs-dir <path>    Canonical cad-daddy logs directory for completion telemetry.

A PID is ended without `--force` only if it is one of those. An instance that is idle, solving or busy belongs to a live
session and may be minutes from a result, and the keeper serves every session, so those need `--force`, which is for
Joey's say-so or the session that owns the instance.

Every process ended is written to `kills.log` in the claims folder with the time, its state, who had launched it and the
command that ended it. Windows only.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import time

HELPERS = ("cwanalysisproc.exe", "star.exe", "sldprocmon.exe", "sldexitapp.exe")
DEAD = ("zombie", "orphan")

# Watching a zombie (20 s) must never accept an orphan (which requires 300 s),
# while an orphan (300 s) that half-closes into a zombie never recovers and stays dead.
_ALLOWED_WATCH_STATES = {
    "zombie": frozenset({"zombie"}),
    "orphan": frozenset({"orphan", "zombie"}),
}


def may_end(state: str, is_keeper: bool, force: bool) -> tuple[bool, str]:
    """(allowed, reason) for ending one SolidWorks instance in this state."""
    if force:
        return True, "forced"
    if is_keeper:
        return False, "it is the keeper, which every session's launches rely on; --force to end it"
    if state in DEAD:
        return True, f"{state}: it can never finish"
    return False, f"{state}: a live session's instance; --force to end it"


WATCH_S = {"zombie": 20, "orphan": 300}
YOUNG_S = 30


def settled(state: str, age_s: float) -> str:
    """A process in its first 30 s has no windows yet and answers nothing: that is starting, not dead."""
    return "unsettled" if state in DEAD and age_s < YOUNG_S else state


def working(state: str, cpu_s: float, watch_s: float) -> bool:
    """An abandoned-looking instance that used a tenth of the watch in CPU time is meshing or reading a result back for
    a client this module has no record of. A half-closed one is not excused: it spins a core for ever."""
    return state == "orphan" and cpu_s > 0.1 * watch_s


def stays_dead(
    look,
    watch_s: float,
    poll_s: float = 5.0,
    sleep=time.sleep,
    expected: str | None = None,
) -> bool:
    """True if `look()` stays in an allowed dead state on every look for `watch_s` seconds.

    One look that shows the instance answering, solving, driven, gone, or transitioning from `zombie` to
    `orphan` ends the watch. An `orphan` that degrades to `zombie` during its 300 s watch remains dead.
    """
    allowed = _ALLOWED_WATCH_STATES.get(expected, frozenset({expected})) if expected is not None else None
    first = look()
    if first not in DEAD:
        return False
    if allowed is not None and first not in allowed:
        return False
    target_states = allowed if allowed is not None else frozenset({first})
    waited = 0.0
    while waited < watch_s:
        sleep(poll_s)
        waited += poll_s
        if look() not in target_states:
            return False
    return True


def _helpers_without_solidworks(keeper=None):
    """Solver and helper processes left behind when their SolidWorks was ended.

    A solver's helper parent can exit while the SolidWorks above it is alive and solving, which breaks the parent chain
    (RULES.md, 2026-11-09). So one counts as left behind only if no running SolidWorks started before it.
    """
    import psutil

    sw_starts = []
    helpers = []
    for p in psutil.process_iter(["name"]):
        try:
            name = (p.info["name"] or "").lower()
            if name == "sldworks.exe" and p.pid != keeper:  # the keeper never solves, and it is older than everything
                sw_starts.append(p.create_time())
            elif name in HELPERS:
                helpers.append(p)
        except psutil.Error:
            pass
    out = []
    for p in helpers:
        try:
            born = p.create_time()
            if (
                time.time() - born > 60
                and not any(a.name().lower() == "sldworks.exe" for a in p.parents())
                and not any(t <= born for t in sw_starts)
            ):
                out.append(p)
        except psutil.Error:
            pass
    return out


def _cpu_s(pid: int) -> float:
    import psutil

    try:
        t = psutil.Process(pid).cpu_times()
        return t.user + t.system
    except psutil.Error:
        return 0.0


def _log(sw, line: str) -> None:
    try:
        d = str(sw._claims().claims_dir())
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "kills.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {line} | by PID {os.getpid()}: {' '.join(sys.argv)}\n")
    except OSError:
        pass


def _process_matches(psutil_mod, pid: int, started_repr: str) -> bool:
    try:
        p = psutil_mod.Process(pid)
        return p.is_running() and repr(p.create_time()) == started_repr
    except Exception:
        return False


@contextmanager
def _dead_sweep_lock(claims_dir: Path, psutil_mod, *, empty_grace_s: float = 5.0):
    """Serialize machine-wide `--dead` sweeps so concurrent forced cancels do not stack duplicate watches."""
    claims_dir.mkdir(parents=True, exist_ok=True)
    lock_path = claims_dir / "sw_kill_dead.lock"
    try:
        own_started = repr(psutil_mod.Process(os.getpid()).create_time())
    except Exception:
        own_started = repr(time.time())
    token = f"{os.getpid()} {own_started}\n"

    acquired = False
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, token.encode("utf-8"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                st = lock_path.stat()
                raw = lock_path.read_text(encoding="utf-8", errors="ignore").strip()
                parts = raw.split(None, 1)
                if len(parts) == 2 and parts[0].isdigit() and _process_matches(psutil_mod, int(parts[0]), parts[1]):
                    yield False, int(parts[0])
                    return
                # Never treat a freshly created empty/partial lock file as stale (creator may still be writing token).
                if not (len(parts) == 2 and parts[0].isdigit()) and (time.time() - st.st_mtime) < empty_grace_s:
                    yield False, None
                    return
                # Holder exited or corrupt lock outlived grace period: re-verify before unlinking stale lock.
                if lock_path.exists() and lock_path.read_text(encoding="utf-8", errors="ignore").strip() == raw:
                    lock_path.unlink(missing_ok=True)
            except OSError:
                yield False, None
                return
        except OSError:
            # Cannot create lock file; proceed rather than silently failing cleanup.
            yield True, os.getpid()
            return

    if not acquired:
        yield False, None
        return

    try:
        yield True, os.getpid()
    finally:
        try:
            if lock_path.exists() and lock_path.read_text(encoding="utf-8", errors="ignore") == token:
                lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _emit_cleanup_finished(
    logs_dir: str,
    job_id: str,
    *,
    rc: int,
    ended_pids: list[int],
    skipped_locked: bool,
) -> None:
    if not logs_dir or not job_id:
        return
    try:
        pc_dir = Path(__file__).resolve().parents[1] / "pc"
        if str(pc_dir) not in sys.path:
            sys.path.insert(0, str(pc_dir))
        import jobs  # noqa: PLC0415

        jobs.append_event(
            Path(logs_dir),
            "cad_cancel_cleanup_finished",
            {
                "job_id": job_id,
                "cleanup_pid": os.getpid(),
                "rc": int(rc),
                "ended_pids": [int(p) for p in ended_pids],
                "skipped_locked": bool(skipped_locked),
            },
        )
    except Exception:
        pass


def _parse_argv(argv: list[str]) -> tuple[str | None, bool, bool, str, str]:
    """Parse CLI args while preserving original positional syntax: `(--list|--dead|--all|<pid>) [--force] ...`."""
    force = False
    skip_live_owners = False
    job_id = ""
    logs_dir = ""
    positional: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--force":
            force = True
        elif a == "--skip-live-owners":
            skip_live_owners = True
        elif a == "--job-id":
            if i + 1 >= len(argv):
                return None, force, skip_live_owners, job_id, logs_dir
            i += 1
            job_id = argv[i]
        elif a == "--logs-dir":
            if i + 1 >= len(argv):
                return None, force, skip_live_owners, job_id, logs_dir
            i += 1
            logs_dir = argv[i]
        else:
            positional.append(a)
        i += 1
    if len(positional) != 1 or not (positional[0] in ("--list", "--dead", "--all") or positional[0].isdigit()):
        return None, force, skip_live_owners, job_id, logs_dir
    return positional[0], force, skip_live_owners, job_id, logs_dir


def main(argv: list[str]) -> int:
    if sys.platform != "win32":
        print("sw_kill.py is Windows only")
        return 2
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import psutil
    import sw_instance as sw

    what, force, skip_live_owners, job_id, logs_dir = _parse_argv(argv)
    if what is None:
        print(__doc__)
        return 2
    if what == "--all" and not force:
        print("--all ends every session's SolidWorks: it needs --force")
        return 2

    ended_pids: list[int] = []
    skipped_locked = False
    code = 0

    def _run_sweep() -> int:
        nonlocal code
        keeper = sw.keeper_pid()

        def look(pid):
            """The instance's state now, or "gone"."""
            for row in sw.status():
                if row[0] == pid:
                    return settled(sw.state(row), row[1])
            return "gone"

        rows = [(row[0], settled(sw.state(row), row[1]), row[0] == keeper, sw.who(row[0])) for row in sw.status()]
        strays = _helpers_without_solidworks(keeper)

        if what == "--list":
            for pid, st, is_keeper, who in rows:
                ok, why = may_end(st, is_keeper, False)
                print(f"{pid:7d} {'would end' if ok else 'keeps':9} {why}  {who}")
            for p in strays:
                print(f"{p.pid:7d} would end  {p.name()} with no SolidWorks above it")
            return 0

        if what.isdigit() and int(what) not in [r[0] for r in rows]:
            print(f"PID {what} is not a running SolidWorks instance")
            return 1

        for pid, st, is_keeper, who in rows:
            if what.isdigit() and int(what) != pid:
                continue
            started = sw._started(pid)
            st = look(pid)  # again, now: an earlier end in this run may have taken half a minute
            if st == "gone":
                continue
            ok, why = may_end(st, is_keeper, force)
            if ok and skip_live_owners and not force and (sw._owner_alive(pid) or sw._solving(pid)):
                ok, why = False, "protected: live owner or solver active"
            if ok and not force:
                print(f"PID {pid} looks {st}; watching it for {WATCH_S[st]} s before ending it")
                cpu0 = _cpu_s(pid)
                if not stays_dead(lambda p=pid: look(p), WATCH_S[st], expected=st):
                    ok, why = False, f"it was {st} but changed while watched: not dead"
                elif working(st, _cpu_s(pid) - cpu0, WATCH_S[st]):
                    ok, why = False, "it used CPU all through the watch: something is driving it; --force to end it"
                elif skip_live_owners and (sw._owner_alive(pid) or sw._solving(pid)):
                    ok, why = False, "protected: live owner or solver active"
            if not ok:
                if what.isdigit():
                    print(f"PID {pid} not ended: {why}")
                    code = 1
                continue
            ended = sw.kill_tree(pid, started)
            if pid in ended:
                sw._drop_owner(pid)
                ended_pids.extend(ended)
                print(f"ended PID {pid} ({why}) and {max(len(ended) - 1, 0)} processes under it")
                _log(sw, f"ended SLDWORKS {pid} state={st} reason={why} who={who!r}")
            elif sw._started(pid) == started:
                print(f"could not end PID {pid}: process survived kill_tree")
                code = 1
            else:
                print(f"PID {pid} already exited before kill")

        if what in ("--dead", "--all"):
            for p in strays:
                try:
                    name = p.name()
                    p.kill()
                    ended_pids.append(int(p.pid))
                    print(f"ended {name} PID {p.pid}: no SolidWorks above it")
                    _log(sw, f"ended {name} {p.pid} with no SolidWorks above it")
                except psutil.Error as e:
                    print(f"could not end PID {p.pid}: {e}")
                    code = 1
        return code

    try:
        if what == "--dead":
            claims_path = Path(str(sw._claims().claims_dir()))
            rescan_path = claims_path / "sw_kill_dead.rescan"
            with _dead_sweep_lock(claims_path, psutil) as (got_lock, holder_pid):
                if not got_lock:
                    skipped_locked = True
                    # Signal the active sweep to perform one follow-up pass so an overlapping cancellation is never lost.
                    try:
                        rescan_path.write_text(f"{os.getpid()} {time.time():.3f}\n", encoding="utf-8")
                    except OSError:
                        pass
                    print(f"another --dead sweep is already running (PID {holder_pid}); queued rescan")
                    return 0
                for _ in range(3):
                    try:
                        rescan_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    pass_rc = _run_sweep()
                    code = max(code, pass_rc)
                    if not rescan_path.exists():
                        break
                return code
        code = _run_sweep()
        return code
    except BaseException:
        code = 1
        raise
    finally:
        _emit_cleanup_finished(logs_dir, job_id, rc=code, ended_pids=ended_pids, skipped_locked=skipped_locked)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
