"""Unit tests for swfea helpers that need no live SolidWorks (Windows only due to pywin32 top-level imports)."""

import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("win32gui", reason="swfea is Windows only")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sw_instance  # noqa: E402
import swfea  # noqa: E402
from swkit import Failed  # noqa: E402


def test_judge_supports_per_entry_need_dict_and_required_keys():
    series = {
        "bulk_vm": [18.0, 18.2, 18.3],       # factor 45 / 18.3 = 2.46
        "layer_tens": [7.5, 7.6, 7.7],       # factor 22.5 / 7.7 = 2.92
    }
    limits = {"bulk_vm": 45.0, "layer_tens": 22.5}

    # With scalar need=2.0 both pass
    r_scalar = swfea.judge(series, limits, need=2.0, required=["bulk_vm", "layer_tens"])
    assert r_scalar["verdict"] == "pass"
    assert r_scalar["need"] == 2.0
    assert "Infinity" not in json.dumps(r_scalar)

    # With per-entry need dict (bulk=2.0, layer=3.0), layer fails at 2.92 < 3.0 even though bulk passes at 2.46 >= 2.0
    r_dict = swfea.judge(
        series,
        limits,
        need={"bulk_vm": 2.0, "layer_tens": 3.0},
        required=["bulk_vm", "layer_tens"],
    )
    assert r_dict["verdict"] == "fail"
    by_name = {row["entry"]: row for row in r_dict["rows"]}
    assert by_name["bulk_vm"]["state"] == "pass"
    assert by_name["bulk_vm"]["need"] == 2.0
    assert by_name["layer_tens"]["state"] == "fail"
    assert by_name["layer_tens"]["need"] == 3.0


def test_judge_rejects_missing_required_or_invalid_need():
    series = {"bulk_vm": [10.0, 10.1, 10.1]}
    limits = {"bulk_vm": 45.0}

    with pytest.raises(Failed, match="missing required entries"):
        swfea.judge(series, limits, required=["bulk_vm", "layer_tens"])

    with pytest.raises(Failed, match="need dict must have the same keys"):
        swfea.judge(series, limits, need={"bulk_vm": 2.0, "extra": 3.0})

    with pytest.raises(Failed, match="need must be finite and over zero"):
        swfea.judge(series, limits, need=0.0)

    with pytest.raises(Failed, match="need must be finite"):
        swfea.judge(series, limits, need={"bulk_vm": float("nan")})

    with pytest.raises(Failed, match="finite limit"):
        swfea.judge(series, {"bulk_vm": float("inf")}, need=2.0)

    with pytest.raises(Failed, match="finite value"):
        swfea.judge({"bulk_vm": [10.0, float("inf"), 10.1]}, limits, need=2.0)


def test_heavy_solve_lock_unifies_with_big_solve_and_preserves_other_owner(tmp_path: Path):
    assert str(swfea.HEAVY_LOCK) == sw_instance.SOLVE_LOCK

    lock = tmp_path / "subdir" / "fea_solve.lock"
    with swfea.heavy_solve_lock("session-a", wait_s=5, path=lock):
        assert lock.is_file()
        owner_content = lock.read_text()
        with pytest.raises(Failed, match="large-solve lock"):
            with swfea.heavy_solve_lock("session-b", wait_s=0.05, path=lock, poll=0.02):
                pass
        # Failed second caller must never unlink session-a's lock
        assert lock.is_file()
        assert lock.read_text() == owner_content
    assert not lock.exists()
