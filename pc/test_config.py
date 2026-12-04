"""Unit tests for pc/config.py standalone configuration loader."""

from pathlib import Path

import config


def test_defaults_load_repo_toml():
    cfg = config.load_config(env={}, include_user=False)
    assert cfg["machine"]["primary"] == "local"
    assert cfg["machine"]["min_free_gb"] == 8.0
    assert cfg["vm"]["name"] == "Windows 11"
    assert cfg["vm"]["omlx_health_url"] == ""
    assert set(cfg["vm"]["profiles"]) >= {"slice", "model", "fea", "heavy"}
    assert "AL6061" in cfg["materials"]
    assert "PA_CF" in cfg["materials"]


def test_explicit_toml_overlay_and_env_precedence(tmp_path: Path):
    custom = tmp_path / "override.toml"
    custom.write_text(
        '[machine]\nmin_free_gb = 12.5\nheavy_nodes = 150000\n[vm]\nname = "CAD-Win"\n',
        encoding="utf-8",
    )
    cfg = config.load_config(custom, env={"CAD_MIN_FREE_GB": "6.0", "CAD_VM_NAME": "Env-VM"}, include_user=False)
    assert cfg["machine"]["min_free_gb"] == 6.0
    assert cfg["machine"]["heavy_nodes"] == 150000
    assert cfg["vm"]["name"] == "Env-VM"
    # Unoverridden profiles remain intact via deep merge
    assert cfg["vm"]["profiles"]["model"]["mem_gb"] == 16


def test_claims_dir_env_precedence(tmp_path: Path):
    d1 = tmp_path / "c1"
    d2 = tmp_path / "c2"
    assert config.claims_dir_from_config(env={"ROARK_CLAIMS_DIR": str(d1)}) == d1
    assert config.claims_dir_from_config(env={"ROARK_CLAIMS_DIR": str(d1), "CAD_CLAIMS_DIR": str(d2)}) == d2


def test_allowed_script_roots_never_implicitly_adds_filesystem_root(monkeypatch):
    root = Path(Path.cwd().anchor).resolve()
    monkeypatch.setattr(Path, "cwd", classmethod(lambda cls: root))
    cfg = config.load_config(env={}, include_user=False)
    roots = config.allowed_script_roots_from_config(cfg, env={})
    assert config.REPO_ROOT.resolve() in roots
    assert root not in roots
