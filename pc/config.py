"""Standalone configuration loader for cad-daddy (stdlib only).

Lookup order:
  1. Path in CAD_DADDY_CONFIG environment variable (if set and exists)
  2. ~/.cad-daddy.toml (personal per-machine override, merged on top of repo defaults)
  3. <repo>/cad_daddy.toml (repository defaults)

Environment variable overrides take highest precedence for runtime limits and paths:
  CAD_MIN_FREE_GB, CAD_HEAVY_NODES, CAD_MAX_NODES, FEA_SOLVE_LOCK,
  CAD_CLAIMS_DIR, ROARK_CLAIMS_DIR, CAD_VM_NAME.
"""

from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULTS: dict[str, Any] = {
    "machine": {
        "primary": "joey-vm",
        "min_free_gb": 8.0,
        "heavy_nodes": 200_000,
        "max_nodes": 450_000,
        "heavy_solve_lock": r"C:\Temp\cad-daddy\fea_solve.lock",
        "claims_dir_windows": r"C:\Temp\cad-daddy\claims",
        "claims_dir_posix": "~/.cad-daddy-claims",
    },
    "vm": {
        "name": "Windows 11",
        "hostname": "joey-vm",
        "host_repo_share": r"Z:\code\cad-daddy",
        "leases_dir_posix": "~/.cad-daddy/vm-leases",
        "leases_dir_windows": r"Z:\.cad-daddy\vm-leases",
        "lease_ttl_s": 900,
        "host_reserve_gb": 16.0,
        "omlx_health_url": "http://127.0.0.1:6002/health",
        "profiles": {
            "slice": {"mem_gb": 16, "cpus": 8, "description": "Slicing and light exports"},
            "model": {"mem_gb": 24, "cpus": 12, "description": "Modelling, selftest, light FEA"},
            "fea": {"mem_gb": 48, "cpus": 16, "description": "Contact FEA and sweeps"},
            "heavy": {"mem_gb": 60, "cpus": 16, "description": "Large FEA runs"},
        },
    },
    "printer": {
        "bed_mm": 256.0,
        "overhang_deg": 45.0,
    },
    "materials": {
        "PETG": {"name": "PETG printed", "EX": 1.9e9, "NUXY": 0.38, "DENS": 1190.0, "SIGYLD": 45e6, "SIGXT": 50e6},
        "STEEL": {"name": "Steel", "EX": 2.1e11, "NUXY": 0.28, "DENS": 7850.0, "SIGYLD": 640e6, "SIGXT": 800e6},
        "BRASS": {"name": "Brass", "EX": 1.0e11, "NUXY": 0.33, "DENS": 8500.0, "SIGYLD": 240e6, "SIGXT": 340e6},
        "AL6061": {"name": "Aluminum 6061-T6", "EX": 6.89e10, "NUXY": 0.33, "DENS": 2700.0, "SIGYLD": 276e6, "SIGXT": 310e6},
        "PA_CF": {"name": "PA12-CF printed", "EX": 6.5e9, "NUXY": 0.36, "DENS": 1150.0, "SIGYLD": 75e6, "SIGXT": 85e6},
    },
}


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in overlay.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _read_toml(path: Path) -> dict[str, Any]:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return data if isinstance(data, dict) else {}


def load_config(path: str | Path | None = None, *, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Load merged cad-daddy configuration (defaults <- repo toml <- user toml <- explicit path <- env)."""
    environ = os.environ if env is None else env
    cfg = copy.deepcopy(DEFAULTS)

    candidates: list[Path] = [REPO_ROOT / "cad_daddy.toml", Path.home() / ".cad-daddy.toml"]
    env_cfg = environ.get("CAD_DADDY_CONFIG")
    if env_cfg:
        candidates.append(Path(env_cfg).expanduser())
    if path is not None:
        candidates.append(Path(path).expanduser())

    seen: set[Path] = set()
    for p in candidates:
        try:
            rp = p.resolve()
        except OSError:
            rp = p
        if rp in seen or not p.is_file():
            continue
        seen.add(rp)
        cfg = _deep_merge(cfg, _read_toml(p))

    m = cfg["machine"]
    if "CAD_MIN_FREE_GB" in environ:
        m["min_free_gb"] = float(environ["CAD_MIN_FREE_GB"])
    if "CAD_HEAVY_NODES" in environ:
        m["heavy_nodes"] = int(environ["CAD_HEAVY_NODES"])
    if "CAD_MAX_NODES" in environ:
        m["max_nodes"] = int(environ["CAD_MAX_NODES"])
    if "FEA_SOLVE_LOCK" in environ:
        m["heavy_solve_lock"] = environ["FEA_SOLVE_LOCK"]
    if "CAD_VM_NAME" in environ:
        cfg["vm"]["name"] = environ["CAD_VM_NAME"]

    return cfg


def claims_dir_from_config(cfg: dict[str, Any] | None = None, *, env: dict[str, str] | None = None) -> Path:
    """Resolve claims directory with backward compatibility for ROARK_CLAIMS_DIR."""
    environ = os.environ if env is None else env
    for key in ("CAD_CLAIMS_DIR", "ROARK_CLAIMS_DIR"):
        if environ.get(key):
            return Path(environ[key]).expanduser()
    c = load_config(env=environ) if cfg is None else cfg
    m = c["machine"]
    if os.name == "nt":
        # Preserve legacy folder on workstations that already use it
        legacy = Path(r"C:\Temp\roark-claims")
        target = Path(m["claims_dir_windows"])
        return legacy if legacy.exists() and not target.exists() else target
    return Path(m["claims_dir_posix"]).expanduser()


def heavy_lock_from_config(cfg: dict[str, Any] | None = None, *, env: dict[str, str] | None = None) -> Path:
    """Resolve heavy-solve lock path, respecting FEA_SOLVE_LOCK and existing legacy lock."""
    environ = os.environ if env is None else env
    if environ.get("FEA_SOLVE_LOCK"):
        return Path(environ["FEA_SOLVE_LOCK"])
    c = load_config(env=environ) if cfg is None else cfg
    target = Path(c["machine"]["heavy_solve_lock"])
    if os.name == "nt":
        legacy = Path(r"C:\joe\.fea_solve.lock")
        if legacy.parent.exists() and not target.parent.exists():
            return legacy
    return target


def vm_leases_dir_from_config(cfg: dict[str, Any] | None = None, *, env: dict[str, str] | None = None) -> Path:
    """Resolve shared VM lease directory (macOS ~/.cad-daddy/vm-leases <-> joey-vm Z:\\.cad-daddy\\vm-leases)."""
    environ = os.environ if env is None else env
    if environ.get("CAD_VM_LEASES_DIR"):
        return Path(environ["CAD_VM_LEASES_DIR"]).expanduser()
    c = load_config(env=environ) if cfg is None else cfg
    vm_cfg = c["vm"]
    if os.name == "nt":
        return Path(vm_cfg["leases_dir_windows"])
    return Path(vm_cfg["leases_dir_posix"]).expanduser()
