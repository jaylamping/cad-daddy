"""Cross-platform unit tests for swfea sidecar cleanup and finally-block hygiene.

Loads solidworks/swfea.py with isolated stub Win32/COM modules when pywin32 is absent
so tests run on macOS, Ubuntu CI, and Windows CI without polluting sys.modules.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import sys
import tempfile
import types
from pathlib import Path

import numpy as np
import pytest

SWFEA_PATH = Path(__file__).resolve().parent / "swfea.py"


class _FakeLong:
    def __init__(self, v: int = 0):
        self.value = v


class _FakeFailed(RuntimeError):
    def __init__(self, what, try_=None, stop=None):
        self.what, self.try_, self.stop = what, try_, stop
        super().__init__(what)


@pytest.fixture()
def swfea_mod(monkeypatch: pytest.MonkeyPatch):
    """Load solidworks/swfea.py in an isolated module object without touching live COM."""
    class _NoopLock:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    if importlib.util.find_spec("win32gui") is None:
        for mod_name in ("win32con", "win32gui", "win32process"):
            monkeypatch.setitem(sys.modules, mod_name, types.ModuleType(mod_name))

        fake_inst = types.ModuleType("sw_instance")
        fake_inst.SOLVE_LOCK = str(Path(tempfile.gettempdir()) / "sw_test_solve.lock")

        @contextlib.contextmanager
        def _fake_big_solve(*args, **kwargs):
            yield

        fake_inst._LaunchLock = _NoopLock
        fake_inst.big_solve = _fake_big_solve
        monkeypatch.setitem(sys.modules, "sw_instance", fake_inst)

        fake_kit = types.ModuleType("swkit")
        fake_kit.NUL = object()
        fake_kit.Failed = _FakeFailed
        fake_kit.L = _FakeLong
        fake_kit.call = lambda obj, name, *args: (
            getattr(obj, name)(*args) if callable(getattr(obj, name)) else getattr(obj, name)
        )
        fake_kit.dispatch_array = lambda items: list(items)
        fake_kit.free_gb = lambda: 16.0
        fake_kit.log = lambda *args, **kwargs: None
        fake_kit.solid_bodies = lambda doc: list(doc.GetBodies2(0, True))
        monkeypatch.setitem(sys.modules, "swkit", fake_kit)

    spec = importlib.util.spec_from_file_location("_swfea_cleanup_under_test", SWFEA_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_LaunchLock", _NoopLock)
    return mod


def test_cleanup_study_sidecars_removes_only_matching_study_scratch(swfea_mod, tmp_path: Path):
    matching = [
        "torso_frame_fea-p1a_SYMM_80.CWR",
        "torso_frame_fea-p1a_SYMM_80.STE",
        "torso_frame_fea-p1a_SYMM_80.ELF",
        "torso_frame_fea-p1a_SYMM_80.GEN",
        "torso_frame_fea-p1a_SYMM_80.LCD",
        "torso_frame_fea-p1a_SYMM_80.gsz",
        "torso_frame_fea-p1a_SYMM_80.LOG",
        "torso_frame_fea-p1a_SYMM_80-BenchMark-Solver.txt",
        "solver_p1a_SYMM_80.swb",
        "solver_p1a_SYMM_80.log",
    ]
    preserved = [
        "torso_frame_fea.SLDPRT",
        "torso_frame_fea-p1a_SYMM_80.SLDPRT",
        "torso_frame_fea-p1a_SYMM_80.STEP",
        "torso_frame_fea-p1a_SYMM_80.STL",
        "torso_frame_fea-p1a_SYMM_80.json",
        "torso_frame_fea-p1a_SYMM_80.npz",
        "torso_frame_fea-p1a_SYMM_80_extra.CWR",
        "torso_frame_fea-OTHER.CWR",
        "other_part-p1a_SYMM_80.CWR",
        "solver_OTHER.swb",
        "runs.log",
        "PerformanceLog.txt",
    ]
    for name in matching + preserved:
        (tmp_path / name).write_bytes(b"data")

    target = tmp_path / "protected_target.txt"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "torso_frame_fea-p1a_SYMM_80.OUT"
    try:
        link.symlink_to(target)
        has_symlink = True
    except OSError:
        has_symlink = False

    removed = swfea_mod.cleanup_study_sidecars(tmp_path, "torso_frame_fea", "p1a_SYMM_80")
    assert removed == len(matching)

    for name in matching:
        assert not (tmp_path / name).exists(), f"{name} should have been removed"
    for name in preserved:
        assert (tmp_path / name).exists(), f"{name} must be preserved"
    if has_symlink:
        assert link.is_symlink()
        assert target.read_text(encoding="utf-8") == "keep"

    assert swfea_mod.cleanup_study_sidecars(tmp_path / "missing", "part", "tag") == 0
    assert swfea_mod.cleanup_study_sidecars(tmp_path, "", "tag") == 0


def test_solver_macro_stages_in_local_temp_and_cleans_up_on_success_and_failure(swfea_mod, tmp_path: Path):
    model_dir = tmp_path / "shared_model_dir"
    model_dir.mkdir()
    doc_path = model_dir / "part.SLDPRT"
    doc_path.write_bytes(b"cad")

    class _FakeDoc:
        GetPathName = str(doc_path)

        def Save3(self, flags, e, w):
            return True

    seen_macros: list[Path] = []
    seen_logs: list[Path] = []
    succeed = {"ok": True}

    class _FakeSW:
        def RunMacro2(self, mac_path, mod, proc, opt, err):
            mac = Path(mac_path)
            seen_macros.append(mac)
            text = mac.read_text(encoding="ascii")
            m = re.search(r'Open "([^"]+)" For Output As #1', text)
            assert m is not None
            mlog = Path(m.group(1))
            seen_logs.append(mlog)
            if succeed["ok"]:
                mlog.write_text("before 0\nset err  0 \nafter 7\n", encoding="ascii")
            else:
                mlog.write_text("before 0\nset err 91 Object variable not set\n", encoding="ascii")

    job_obj = types.SimpleNamespace(sw=_FakeSW())
    doc = _FakeDoc()

    # Default folder=None: staged in local %TEMP%, never in model_dir, cleaned up after return
    out = swfea_mod.solver_macro(job_obj, doc, "ST1", 1)
    assert "set err  0" in out
    assert len(seen_macros) == 1
    assert seen_macros[0].parent != model_dir
    assert Path(tempfile.gettempdir()).resolve() in seen_macros[0].resolve().parents
    assert not seen_macros[0].exists()
    assert not seen_logs[0].exists()
    assert not seen_macros[0].parent.exists()
    assert list(model_dir.iterdir()) == [doc_path]

    # Failure path: staging dir and files are still cleaned up in finally
    succeed["ok"] = False
    with pytest.raises(swfea_mod.Failed, match="solver macro did not set the solver"):
        swfea_mod.solver_macro(job_obj, doc, "ST1", 1)
    assert not seen_macros[1].exists()
    assert not seen_logs[1].exists()
    assert not seen_macros[1].parent.exists()

    # Explicit folder (backwards compatibility): macro and log are still cleaned up in finally
    succeed["ok"] = True
    out2 = swfea_mod.solver_macro(job_obj, doc, "ST2", 1, folder=model_dir)
    assert "set err  0" in out2
    assert not (model_dir / "solver_ST2.swb").exists()
    assert not (model_dir / "solver_ST2.log").exists()


def _build_fake_fea_env(tmp_path: Path, study_tag: str, *, run_analysis_exc=None, delete_study_exc=None):
    doc_path = tmp_path / "torso_frame_fea.SLDPRT"
    doc_path.write_bytes(b"sldprt")

    sidecars = [
        tmp_path / f"torso_frame_fea-{study_tag}.CWR",
        tmp_path / f"torso_frame_fea-{study_tag}.STE",
        tmp_path / f"torso_frame_fea-{study_tag}.gsz",
        tmp_path / f"torso_frame_fea-{study_tag}-BenchMark-Solver.txt",
    ]
    events: list[str] = []

    class _FakeMat:
        MaterialUnits = 0
        MaterialName = ""

        def SetPropertyByName2(self, k, v, flag):
            pass

    class _FakeBody:
        SolidBodyName = "SolidBody 1(FRAME)"
        GetDefaultMaterial = _FakeMat()

        def SetSolidBodyMaterial(self, mt):
            return 0

    class _FakeComp:
        SolidBodyCount = 1

        def GetSolidBodyAt(self, k, err):
            return _FakeBody()

    class _FakeSolidMgr:
        def GetComponentAt(self, idx, err):
            return _FakeComp()

    class _FakeLBC:
        def AddRestraint(self, kind, faces, nul, err):
            err.value = 0

        def AddForce3(self, *args):
            args[-1].value = 0

    class _FakeMesh:
        Quality = 0
        NodeCount = 2
        ElementCount = 1

        def GetNodeDataFromEntity(self, body, err):
            return np.array([1, 0.0, 0.0, 0.0, 2, 0.01, 0.0, 0.0])

        def GetNodes(self):
            return np.array([1, 0.0, 0.0, 0.0, 2, 0.01, 0.0, 0.0])

    class _FakeResults:
        def GetStressForEntities3(self, *args):
            return np.array([1, 5.0, 2, 10.0])

        def GetStressForEntities2(self, *args):
            return np.array([1, 5.0])

        def GetDisplacementForEntities(self, *args):
            return np.array([1, 0.1, 2, 0.2])

    class _FakeStudy:
        SolidManager = _FakeSolidMgr()
        LoadsAndRestraintsManager = _FakeLBC()
        ContactManager = types.SimpleNamespace()
        Mesh = _FakeMesh()
        Results = _FakeResults()

        def CreateMesh(self, *args):
            return 0

        def RunAnalysis(self):
            for p in sidecars:
                p.write_bytes(b"sim-scratch")
            if run_analysis_exc is not None:
                raise run_analysis_exc
            return 0

    class _FakeStudyMgr:
        def CreateNewStudy3(self, tag, kind, mesh_type, err):
            err.value = 0
            events.append(f"create:{tag}")
            return _FakeStudy()

        def DeleteStudy(self, tag):
            events.append(f"delete:{tag}")
            if delete_study_exc is not None:
                raise delete_study_exc

    class _FakeSW:
        def RunMacro2(self, mac_path, mod, proc, opt, err):
            text = Path(mac_path).read_text(encoding="ascii")
            m = re.search(r'Open "([^"]+)" For Output As #1', text)
            assert m is not None
            Path(m.group(1)).write_text("before 0\nset err  0 \nafter 7\n", encoding="ascii")

    class _FakeDoc:
        GetPathName = str(doc_path)
        _bodies = [object()]

        def GetBodies2(self, kind, top_only):
            return list(self._bodies)

        def Save3(self, flags, e, w):
            events.append("save")
            return True

        def ClearSelection2(self, flag):
            pass

    class _FakeFace:
        def GetArea(self):
            return 1.0

    sm = _FakeStudyMgr()
    cw = types.SimpleNamespace(ActiveDoc=types.SimpleNamespace(StudyManager=sm))
    j = types.SimpleNamespace(
        sw=_FakeSW(),
        inst=types.SimpleNamespace(pid=os.getpid()),
        simulation=lambda: cw,
    )
    return j, _FakeDoc(), [_FakeFace()], doc_path, sidecars, events


def test_static_cleans_study_and_sidecars_on_runanalysis_crash(swfea_mod, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Reproduces job 20261205-111930-13c25917 (events.jsonl L220) where RunAnalysis raised a COM error."""
    monkeypatch.setattr(swfea_mod, "_solver_dialogs", lambda pid, stop, seen: stop.wait(0.05))
    monkeypatch.delenv("SWFEA_KEEP", raising=False)

    tag = "p1a_SYMM_80"
    j, doc, faces, doc_path, sidecars, events = _build_fake_fea_env(
        tmp_path,
        tag,
        run_analysis_exc=RuntimeError("(-2147417851, 'The server threw an exception.', None, None)"),
    )
    mat = {"name": "PETG", "EX": 2.0e9, "NUXY": 0.38, "DENS": 1270.0, "SIGYLD": 45e6, "SIGXT": 45e6}

    with pytest.raises(RuntimeError, match="-2147417851"):
        swfea_mod.static(
            j, doc, tag, mat,
            fixtures=[("fixed", faces)],
            loads=[("normal", faces, 100.0)],
            el=8.0,
            solver=swfea_mod.SOLVER_DIRECT,
            keep_study=False,
        )

    assert f"delete:{tag}" in events
    assert doc_path.exists()
    for p in sidecars:
        assert not p.exists(), f"leaked sidecar {p.name} after RunAnalysis failure"
    assert not list(tmp_path.glob("solver_*"))


def test_static_cleans_sidecars_even_when_delete_study_fails(swfea_mod, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(swfea_mod, "_solver_dialogs", lambda pid, stop, seen: stop.wait(0.05))
    monkeypatch.delenv("SWFEA_KEEP", raising=False)

    tag = "p1a_CRASH"
    j, doc, faces, doc_path, sidecars, events = _build_fake_fea_env(
        tmp_path,
        tag,
        run_analysis_exc=RuntimeError("RPC server unavailable"),
        delete_study_exc=RuntimeError("COM dead"),
    )
    mat = {"name": "PETG", "EX": 2.0e9, "NUXY": 0.38, "DENS": 1270.0, "SIGYLD": 45e6, "SIGXT": 45e6}

    # Original RunAnalysis exception must propagate (not be masked by DeleteStudy error)
    with pytest.raises(RuntimeError, match="RPC server unavailable"):
        swfea_mod.static(
            j, doc, tag, mat,
            fixtures=[("fixed", faces)],
            loads=[("normal", faces, 100.0)],
            el=8.0,
            keep_study=False,
        )

    assert f"delete:{tag}" in events
    assert doc_path.exists()
    for p in sidecars:
        assert not p.exists(), f"leaked sidecar {p.name} when COM died"


def test_static_cleans_sidecars_on_success_and_respects_keep_study(swfea_mod, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(swfea_mod, "_solver_dialogs", lambda pid, stop, seen: stop.wait(0.05))
    monkeypatch.delenv("SWFEA_KEEP", raising=False)
    mat = {"name": "PETG", "EX": 2.0e9, "NUXY": 0.38, "DENS": 1270.0, "SIGYLD": 45e6, "SIGXT": 45e6}

    # keep_study=False: study and sidecars are cleaned up on success
    tag1 = "p1a_OK"
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir(exist_ok=True)
    j1, doc1, faces1, doc_path1, sidecars1, events1 = _build_fake_fea_env(clean_dir, tag1)
    r1 = swfea_mod.static(
        j1, doc1, tag1, mat,
        fixtures=[("fixed", faces1)],
        loads=[("normal", faces1, 100.0)],
        el=8.0,
        solver=swfea_mod.SOLVER_DIRECT,
        keep_study=False,
    )
    assert r1.nodes == 2
    assert f"delete:{tag1}" in events1
    assert "save" in events1
    for p in sidecars1:
        assert not p.exists()
    assert doc_path1.exists()

    # keep_study=True: study and sidecars are preserved
    tag2 = "p1a_KEEP"
    (tmp_path / "keep").mkdir(exist_ok=True)
    j2, doc2, faces2, doc_path2, sidecars2, events2 = _build_fake_fea_env(tmp_path / "keep", tag2)
    r2 = swfea_mod.static(
        j2, doc2, tag2, mat,
        fixtures=[("fixed", faces2)],
        loads=[("normal", faces2, 100.0)],
        el=8.0,
        keep_study=True,
    )
    assert r2.nodes == 2
    assert f"delete:{tag2}" not in events2
    for p in sidecars2:
        assert p.exists()
