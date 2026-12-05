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


def _eval_vba_expr(expr: str) -> str:
    """Evaluate a VBA string concatenation of double-quoted literals and ChrW(int) calls."""
    out: list[str] = []
    for part in expr.split(" & "):
        tok = part.strip()
        if tok.startswith('"') and tok.endswith('"'):
            out.append(tok[1:-1])
        else:
            m = re.fullmatch(r"ChrW\((-?\d+)\)", tok)
            assert m is not None, f"unexpected VBA token: {tok!r}"
            val = int(m.group(1))
            if val < 0:
                val += 65536
            out.append(chr(val))
    # Recombine UTF-16 code units if surrogate pairs exist
    raw = b"".join(ord(c).to_bytes(2, "little") for c in "".join(out))
    return raw.decode("utf-16-le")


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
        "torso_frame_fea-p1a_SYMM_80.BMC",
        "torso_frame_fea-p1a_SYMM_80.CWR",
        "torso_frame_fea-p1a_SYMM_80.STE",
        "torso_frame_fea-p1a_SYMM_80.ELF",
        "torso_frame_fea-p1a_SYMM_80.GEN",
        "torso_frame_fea-p1a_SYMM_80.LCD",
        "torso_frame_fea-p1a_SYMM_80.gsz",
        "torso_frame_fea-p1a_SYMM_80.LOG",
        "torso_frame_fea-p1a_SYMM_80-BenchMark-Solver.txt",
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
        "solver_p1a_SYMM_80.swb",
        "solver_p1a_SYMM_80.log",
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


def test_cleanup_study_sidecars_preserves_preexisting_colliding_files(swfea_mod, tmp_path: Path):
    """Colliding names (`part` + `extra-TAG` vs pre-existing `part-extra` + `TAG`) must not delete foreign files."""
    foreign_cwr = tmp_path / "part-extra-TAG.CWR"
    foreign_cwr.write_bytes(b"owned-by-part-extra")

    preexisting = swfea_mod._snapshot_sidecars(tmp_path, "part", "extra-TAG")
    assert preexisting == {"part-extra-tag.cwr"}

    # New sidecar created during this run IS cleaned, while pre-existing colliding file is preserved
    new_bmc = tmp_path / "part-extra-TAG.BMC"
    new_bmc.write_bytes(b"new-scratch")
    removed = swfea_mod.cleanup_study_sidecars(tmp_path, "part", "extra-TAG", preexisting=preexisting)
    assert removed == 1
    assert foreign_cwr.exists()
    assert foreign_cwr.read_bytes() == b"owned-by-part-extra"
    assert not new_bmc.exists()


def test_cleanup_study_sidecars_swallows_permission_error_on_is_dir(swfea_mod, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    def _deny(self):
        raise PermissionError("access denied")

    monkeypatch.setattr(Path, "is_dir", _deny)
    assert swfea_mod._snapshot_sidecars(tmp_path, "part", "TAG") is None
    assert swfea_mod.cleanup_study_sidecars(tmp_path, "part", "TAG") == 0


def test_vba_str_encodes_ascii_non_ascii_and_quotes(swfea_mod):
    assert swfea_mod._vba_str(r"C:\Temp\solver.log") == r'"C:\Temp\solver.log"'
    for sample in (
        r"C:\Users\José\AppData\Local\Temp\solver.log",
        'study"quoted',
        "café\tline",
        "",
    ):
        encoded = swfea_mod._vba_str(sample)
        encoded.encode("ascii")
        assert _eval_vba_expr(encoded) == sample


def test_solver_macro_stages_in_private_temp_and_handles_unicode_and_explicit_folder(
    swfea_mod, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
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
            text = mac.read_bytes().decode("ascii")
            m = re.search(r"Open (.+) For Output As #1", text)
            assert m is not None
            mlog = Path(_eval_vba_expr(m.group(1)))
            seen_logs.append(mlog)
            if succeed["ok"]:
                mlog.write_text("before 0\nset err  0 \nafter 7\n", encoding="ascii")
            elif succeed["ok"] is False:
                mlog.write_text("before 0\nset err 91 Object variable not set\n", encoding="ascii")
            # else None: simulate RunMacro2 failing before opening the log

    job_obj = types.SimpleNamespace(sw=_FakeSW())
    doc = _FakeDoc()

    # Non-ASCII local %TEMP% path (default folder=None): encodes cleanly as ASCII VBA and cleans up
    unicode_tmp = tmp_path / "temp_café"
    unicode_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(unicode_tmp))

    out = swfea_mod.solver_macro(job_obj, doc, 'ST"1', 1)
    assert "set err  0" in out
    assert len(seen_macros) == 1
    assert unicode_tmp.resolve() in seen_macros[0].resolve().parents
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

    # Explicit folder: uses a private subdirectory, never overwriting or deleting pre-existing files/symlinks
    pre_log = model_dir / "solver_ST2.log"
    pre_log.write_text("existing-log", encoding="utf-8")
    symlink_target = tmp_path / "victim.txt"
    symlink_target.write_text("untouched", encoding="utf-8")
    pre_swb = model_dir / "solver_ST2.swb"
    try:
        pre_swb.symlink_to(symlink_target)
        has_symlink = True
    except OSError:
        pre_swb.write_text("existing-swb", encoding="utf-8")
        has_symlink = False

    succeed["ok"] = None
    with pytest.raises(swfea_mod.Failed, match="solver macro did not set the solver"):
        swfea_mod.solver_macro(job_obj, doc, "ST2", 1, folder=model_dir)

    assert pre_log.read_text(encoding="utf-8") == "existing-log"
    if has_symlink:
        assert pre_swb.is_symlink()
        assert symlink_target.read_text(encoding="utf-8") == "untouched"
    else:
        assert pre_swb.read_text(encoding="utf-8") == "existing-swb"
    assert not list(model_dir.glob("swfea_macro_*"))


def _build_fake_fea_env(
    tmp_path: Path,
    study_tag: str,
    *,
    part_name: str = "torso_frame_fea.SLDPRT",
    run_analysis_exc=None,
    delete_study_exc=None,
    fail_final_save: bool = False,
):
    doc_path = tmp_path / part_name
    doc_path.write_bytes(b"sldprt")
    stem = doc_path.stem

    sidecars = [
        tmp_path / f"{stem}-{study_tag}.BMC",
        tmp_path / f"{stem}-{study_tag}.CWR",
        tmp_path / f"{stem}-{study_tag}.STE",
        tmp_path / f"{stem}-{study_tag}.gsz",
        tmp_path / f"{stem}-{study_tag}-BenchMark-Solver.txt",
    ]
    events: list[str] = []
    state = {"after_analysis": False}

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
            state["after_analysis"] = True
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
            text = Path(mac_path).read_bytes().decode("ascii")
            m = re.search(r"Open (.+) For Output As #1", text)
            assert m is not None
            Path(_eval_vba_expr(m.group(1))).write_text("before 0\nset err  0 \nafter 7\n", encoding="ascii")

    class _FakeDoc:
        GetPathName = str(doc_path)
        _bodies = [object()]

        def GetBodies2(self, kind, top_only):
            return list(self._bodies)

        def Save3(self, flags, e, w):
            events.append("save")
            if fail_final_save and state["after_analysis"]:
                return False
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


def test_static_preserves_sidecars_when_study_may_remain_saved_in_doc(
    swfea_mod, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """If DeleteStudy fails or final Save3 fails after study was saved, do not erase the surviving study's .CWR."""
    monkeypatch.setattr(swfea_mod, "_solver_dialogs", lambda pid, stop, seen: stop.wait(0.05))
    monkeypatch.delenv("SWFEA_KEEP", raising=False)
    mat = {"name": "PETG", "EX": 2.0e9, "NUXY": 0.38, "DENS": 1270.0, "SIGYLD": 45e6, "SIGXT": 45e6}

    # Case 1: DeleteStudy raises on successful run -> study saved in doc -> sidecars preserved
    d1 = tmp_path / "delete_fails_on_success"
    d1.mkdir()
    j1, doc1, faces1, _, sidecars1, _ = _build_fake_fea_env(
        d1, "ST_KEEP1", delete_study_exc=RuntimeError("cannot delete")
    )
    r1 = swfea_mod.static(
        j1, doc1, "ST_KEEP1", mat,
        fixtures=[("fixed", faces1)],
        loads=[("normal", faces1, 100.0)],
        el=8.0,
        solver=swfea_mod.SOLVER_DIRECT,
        keep_study=False,
    )
    assert r1.nodes == 2
    for p in sidecars1:
        assert p.exists(), f"erased {p.name} even though DeleteStudy failed and study was saved"

    # Case 2: solver_macro saved study, then final Save3 fails -> study remains on disk -> sidecars preserved
    d2 = tmp_path / "save_fails_after_delete"
    d2.mkdir()
    j2, doc2, faces2, _, sidecars2, _ = _build_fake_fea_env(
        d2, "ST_KEEP2", fail_final_save=True
    )
    with pytest.raises(swfea_mod.Failed, match="save failed"):
        swfea_mod.static(
            j2, doc2, "ST_KEEP2", mat,
            fixtures=[("fixed", faces2)],
            loads=[("normal", faces2, 100.0)],
            el=8.0,
            solver=swfea_mod.SOLVER_DIRECT,
            keep_study=False,
        )
    for p in sidecars2:
        assert p.exists(), f"erased {p.name} even though final Save3 failed"

    # Case 3: solver=None (never saved study in doc), RunAnalysis + DeleteStudy both fail -> sidecars cleaned
    d3 = tmp_path / "unsaved_crash"
    d3.mkdir()
    j3, doc3, faces3, doc_path3, sidecars3, events3 = _build_fake_fea_env(
        d3,
        "ST_CRASH",
        run_analysis_exc=RuntimeError("RPC server unavailable"),
        delete_study_exc=RuntimeError("COM dead"),
    )
    with pytest.raises(RuntimeError, match="RPC server unavailable"):
        swfea_mod.static(
            j3, doc3, "ST_CRASH", mat,
            fixtures=[("fixed", faces3)],
            loads=[("normal", faces3, 100.0)],
            el=8.0,
            keep_study=False,
        )
    assert "delete:ST_CRASH" in events3
    assert doc_path3.exists()
    for p in sidecars3:
        assert not p.exists(), f"leaked unsaved crashed sidecar {p.name}"


def test_static_cleanup_error_never_masks_solve_exception(swfea_mod, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(swfea_mod, "_solver_dialogs", lambda pid, stop, seen: stop.wait(0.05))
    monkeypatch.delenv("SWFEA_KEEP", raising=False)
    mat = {"name": "PETG", "EX": 2.0e9, "NUXY": 0.38, "DENS": 1270.0, "SIGYLD": 45e6, "SIGXT": 45e6}

    j, doc, faces, _, _, _ = _build_fake_fea_env(
        tmp_path, "ST_MASK", run_analysis_exc=RuntimeError("original RunAnalysis failure")
    )
    monkeypatch.setattr(
        swfea_mod,
        "cleanup_study_sidecars",
        lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError("fs denied")),
    )
    with pytest.raises(RuntimeError, match="original RunAnalysis failure"):
        swfea_mod.static(
            j, doc, "ST_MASK", mat,
            fixtures=[("fixed", faces)],
            loads=[("normal", faces, 100.0)],
            el=8.0,
            keep_study=False,
        )


def test_static_cleans_sidecars_on_success_and_respects_keep_study_and_preexisting(
    swfea_mod, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr(swfea_mod, "_solver_dialogs", lambda pid, stop, seen: stop.wait(0.05))
    monkeypatch.delenv("SWFEA_KEEP", raising=False)
    mat = {"name": "PETG", "EX": 2.0e9, "NUXY": 0.38, "DENS": 1270.0, "SIGYLD": 45e6, "SIGXT": 45e6}

    # keep_study=False: newly created sidecars cleaned, pre-existing colliding file preserved
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    foreign = clean_dir / "part-extra-TAG.CWR"
    foreign.write_bytes(b"foreign-study")
    j1, doc1, faces1, doc_path1, sidecars1, events1 = _build_fake_fea_env(
        clean_dir, "extra-TAG", part_name="part.SLDPRT"
    )
    r1 = swfea_mod.static(
        j1, doc1, "extra-TAG", mat,
        fixtures=[("fixed", faces1)],
        loads=[("normal", faces1, 100.0)],
        el=8.0,
        solver=swfea_mod.SOLVER_DIRECT,
        keep_study=False,
    )
    assert r1.nodes == 2
    assert "delete:extra-TAG" in events1
    assert "save" in events1
    assert foreign.exists()  # pre-existing colliding file preserved!
    for p in sidecars1:
        if p != foreign:
            assert not p.exists()
    assert doc_path1.exists()

    # keep_study=True: study and sidecars are preserved
    keep_dir = tmp_path / "keep"
    keep_dir.mkdir()
    j2, doc2, faces2, _, sidecars2, events2 = _build_fake_fea_env(keep_dir, "p1a_KEEP")
    r2 = swfea_mod.static(
        j2, doc2, "p1a_KEEP", mat,
        fixtures=[("fixed", faces2)],
        loads=[("normal", faces2, 100.0)],
        el=8.0,
        keep_study=True,
    )
    assert r2.nodes == 2
    assert "delete:p1a_KEEP" not in events2
    for p in sidecars2:
        assert p.exists()
