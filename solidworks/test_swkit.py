"""Unit tests for swkit export safety and verification (Windows only due to pywin32 top-level imports)."""

import struct
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

pytest.importorskip("pythoncom", reason="swkit is Windows only")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import swkit  # noqa: E402


def _make_valid_binary_stl(n_tris: int = 2) -> bytes:
    header = b"cad-daddy test stl".ljust(80, b"\x00")
    body = b"".join(struct.pack("<12fH", *([0.0] * 12), 0) for _ in range(n_tris))
    return header + struct.pack("<I", n_tris) + body


class _FakeDoc:
    def __init__(self, title: str = "part.SLDPRT"):
        self.GetTitle = title
        self.cleared = 0
        self.rebuilt = 0

    def ClearSelection2(self, flag: bool):
        self.cleared += 1

    def ForceRebuild3(self, top_only: bool):
        self.rebuilt += 1


class _FakeSW:
    def __init__(self):
        self.activated: list[str] = []

    def ActivateDoc3(self, title, use_prefs, opt, errs):
        self.activated.append(title)
        return None


def test_verify_export_checks_stl_and_step(tmp_path: Path):
    good_stl = tmp_path / "good.stl"
    good_stl.write_bytes(_make_valid_binary_stl(2))
    swkit._verify_export(good_stl)

    zero_stl = tmp_path / "zero.stl"
    zero_stl.write_bytes(_make_valid_binary_stl(0))
    with pytest.raises(swkit.Failed, match="0 triangles"):
        swkit._verify_export(zero_stl)

    corrupt_stl = tmp_path / "corrupt.stl"
    corrupt_stl.write_bytes(b"not an stl file")
    with pytest.raises(swkit.Failed, match="not a valid"):
        swkit._verify_export(corrupt_stl)

    bad_ascii_stl = tmp_path / "bad_ascii.stl"
    bad_ascii_stl.write_text("solid x\nvertex foo bar baz\nvertex 0 0 0\nvertex 1 0 0\nendsolid x\n", encoding="ascii")
    with pytest.raises(swkit.Failed, match="non-numeric ASCII STL vertex"):
        swkit._verify_export(bad_ascii_stl)

    good_step = tmp_path / "good.step"
    good_step.write_bytes(b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n")
    swkit._verify_export(good_step)

    trunc_step = tmp_path / "trunc.step"
    trunc_step.write_bytes(b"ISO-10303-21;\nHEADER;\n")
    with pytest.raises(swkit.Failed, match="ISO-10303-21"):
        swkit._verify_export(trunc_step)


def test_export_clears_selection_publishes_atomically_and_preserves_prior_on_failure(tmp_path: Path, monkeypatch):
    @contextmanager
    def _noop_prefs(sw):
        yield

    monkeypatch.setattr(swkit, "export_prefs", _noop_prefs)
    sw = _FakeSW()
    d = _FakeDoc("widget.SLDPRT")
    target = tmp_path / "widget.stl"
    original_bytes = _make_valid_binary_stl(1)
    target.write_bytes(original_bytes)

    # Case 1: save_as writes corrupt bytes -> verification fails, prior good artifact survives untouched, no tmp left
    def _bad_save_as(doc, out_path):
        Path(out_path).write_bytes(b"garbage")

    monkeypatch.setattr(swkit, "save_as", _bad_save_as)
    with pytest.raises(swkit.Failed):
        swkit.export(sw, d, target)
    assert sw.activated == ["widget.SLDPRT"]
    assert d.cleared == 1
    assert d.rebuilt == 1
    assert target.read_bytes() == original_bytes
    assert [p.name for p in tmp_path.iterdir()] == ["widget.stl"]

    # Case 2: save_as writes valid STL to temp path -> atomically replaces target
    new_bytes = _make_valid_binary_stl(4)

    def _good_save_as(doc, out_path):
        assert Path(out_path) != target
        assert Path(out_path).suffix == ".stl"
        Path(out_path).write_bytes(new_bytes)

    monkeypatch.setattr(swkit, "save_as", _good_save_as)
    swkit.export(sw, d, target)
    assert d.cleared == 2
    assert target.read_bytes() == new_bytes
    assert [p.name for p in tmp_path.iterdir()] == ["widget.stl"]
