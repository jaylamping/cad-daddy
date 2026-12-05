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
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULTS: dict[str, Any] = {
    "machine": {
        "primary": "local",
        "min_free_gb": 8.0,
        "heavy_nodes": 200_000,
        "max_nodes": 450_000,
        "heavy_solve_lock": r"C:\Temp\cad-daddy\fea_solve.lock",
        "claims_dir_windows": r"C:\Temp\cad-daddy\claims",
        "claims_dir_posix": "~/.cad-daddy-claims",
    },
    "vm": {
        "name": "Windows 11",
        "hostname": "cad-vm",
        "share_drive": "Z:",
        "host_repo_share": "",
        "leases_dir_posix": "~/.cad-daddy/vm-leases",
        "leases_dir_windows": r"Z:\.cad-daddy\vm-leases",
        "lease_ttl_s": 900,
        "host_reserve_gb": 12.0,
        "omlx_health_url": "",
        "omlx_key_file": "",
        "profiles": {
            "slice": {"mem_gb": 8, "cpus": 4, "description": "Slicing and light exports"},
            "model": {"mem_gb": 16, "cpus": 8, "description": "Modelling, selftest, light FEA"},
            "fea": {"mem_gb": 32, "cpus": 12, "description": "Contact FEA and sweeps"},
            "heavy": {"mem_gb": 48, "cpus": 16, "description": "Large FEA runs"},
        },
    },
    "logs": {
        "dir_posix": "~/.cad-daddy/logs",
        "dir_windows": r"Z:\.cad-daddy\logs",
        "scratch_dir_windows": r"C:\Temp\cad-daddy\jobs",
        "scratch_dir_posix": "~/.cad-daddy/scratch",
    },
    "backend": {
        "default": "auto",
        "endpoint": "",
        "token_file": "~/.cad-daddy/api.token",
        "serve_host": "127.0.0.1",
        "serve_port": 8443,
        "allowed_script_roots": [],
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


def load_config(
    path: str | Path | None = None,
    *,
    env: dict[str, str] | None = None,
    include_user: bool = True,
) -> dict[str, Any]:
    """Load merged cad-daddy configuration (defaults <- repo toml <- optional ~/.cad-daddy.toml <- explicit path <- env)."""
    environ = os.environ if env is None else env
    cfg = copy.deepcopy(DEFAULTS)

    candidates: list[Path] = [REPO_ROOT / "cad_daddy.toml"]
    if include_user:
        candidates.append(Path.home() / ".cad-daddy.toml")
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
    if "CAD_BACKEND" in environ:
        cfg["backend"]["default"] = environ["CAD_BACKEND"]
    if "CAD_ENDPOINT" in environ:
        cfg["backend"]["endpoint"] = environ["CAD_ENDPOINT"]
    if "CAD_ALLOWED_SCRIPT_ROOTS" in environ:
        raw_roots = environ["CAD_ALLOWED_SCRIPT_ROOTS"]
        cfg["backend"]["allowed_script_roots"] = [r.strip() for r in raw_roots.split(os.pathsep) if r.strip()]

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
    """Resolve heavy-solve lock path: FEA_SOLVE_LOCK > explicit config > C:\\joe\\.fea_solve.lock > %TEMP%\\fea_solve.lock."""
    environ = os.environ if env is None else env
    if environ.get("FEA_SOLVE_LOCK"):
        return Path(environ["FEA_SOLVE_LOCK"])
    c = load_config(env=environ) if cfg is None else cfg
    configured = str(c["machine"].get("heavy_solve_lock") or "").strip()
    if configured:
        return Path(configured)
    if os.name == "nt":
        if os.path.isdir(r"C:\joe"):
            return Path(r"C:\joe\.fea_solve.lock")
        return Path(os.path.join(environ.get("TEMP") or tempfile.gettempdir(), "fea_solve.lock"))
    return Path(tempfile.gettempdir()) / "fea_solve.lock"


def guest_repo_share_from_config(cfg: dict[str, Any] | None = None, *, env: dict[str, str] | None = None) -> str:
    """Resolve the Windows VM share path for this repository (explicit config or auto-mapped from $HOME -> share_drive)."""
    environ = os.environ if env is None else env
    if environ.get("CAD_GUEST_REPO_SHARE"):
        return environ["CAD_GUEST_REPO_SHARE"].strip()
    c = load_config(env=environ) if cfg is None else cfg
    configured = str(c["vm"].get("host_repo_share") or "").strip()
    if configured:
        return configured
    drive = str(c["vm"].get("share_drive") or "Z:").rstrip("\\/")
    try:
        rel = REPO_ROOT.resolve().relative_to(Path.home().resolve())
        return f"{drive}\\" + "\\".join(rel.parts) if rel.parts else f"{drive}\\"
    except ValueError:
        return f"{drive}\\code\\cad-daddy"


def vm_leases_dir_from_config(cfg: dict[str, Any] | None = None, *, env: dict[str, str] | None = None) -> Path:
    """Resolve shared VM lease directory (macOS ~/.cad-daddy/vm-leases <-> VM share, with native Windows fallback)."""
    environ = os.environ if env is None else env
    if environ.get("CAD_VM_LEASES_DIR"):
        return Path(environ["CAD_VM_LEASES_DIR"]).expanduser()
    c = load_config(env=environ) if cfg is None else cfg
    vm_cfg = c["vm"]
    if os.name == "nt":
        target = Path(vm_cfg["leases_dir_windows"])
        if not target.drive or Path(target.drive + "\\").exists():
            return target
        return Path.home() / ".cad-daddy" / "vm-leases"
    return Path(vm_cfg["leases_dir_posix"]).expanduser()


def allowed_script_roots_from_config(cfg: dict[str, Any] | None = None, *, env: dict[str, str] | None = None) -> list[Path]:
    """Resolve allowed root directories for submitted scripts."""
    environ = os.environ if env is None else env
    c = load_config(env=environ) if cfg is None else cfg
    configured = c.get("backend", {}).get("allowed_script_roots") or []
    if configured:
        return [Path(p).expanduser().resolve() for p in configured]
    roots = [REPO_ROOT.resolve()]
    try:
        cwd = Path.cwd().resolve()
        # Never implicitly allow an entire filesystem/drive root (e.g. C:\ under prlctl exec or /).
        if cwd.parent != cwd and cwd not in roots:
            roots.append(cwd)
    except OSError:
        pass
    return roots


def logs_dir_from_config(cfg: dict[str, Any] | None = None, *, env: dict[str, str] | None = None) -> Path:
    """Resolve canonical append-only log & job manifest sink (macOS ~/.cad-daddy/logs <-> joey-vm Z:\\.cad-daddy\\logs)."""
    environ = os.environ if env is None else env
    if environ.get("CAD_LOGS_DIR"):
        return Path(environ["CAD_LOGS_DIR"]).expanduser()
    c = load_config(env=environ) if cfg is None else cfg
    logs_cfg = c["logs"]
    if os.name == "nt":
        target = Path(logs_cfg["dir_windows"])
        # On native Windows workstations without a Z: share, fall back cleanly to local user home
        if not target.drive or Path(target.drive + "\\").exists():
            return target
        return Path.home() / ".cad-daddy" / "logs"
    return Path(logs_cfg["dir_posix"]).expanduser()


def scratch_dir_from_config(cfg: dict[str, Any] | None = None, *, env: dict[str, str] | None = None) -> Path:
    """Resolve fast local scratch directory for active SolidWorks job files."""
    environ = os.environ if env is None else env
    if environ.get("CAD_SCRATCH_DIR"):
        return Path(environ["CAD_SCRATCH_DIR"]).expanduser()
    c = load_config(env=environ) if cfg is None else cfg
    logs_cfg = c["logs"]
    if os.name == "nt":
        return Path(logs_cfg["scratch_dir_windows"])
    return Path(logs_cfg["scratch_dir_posix"]).expanduser()


def api_token_from_config(cfg: dict[str, Any] | None = None, *, env: dict[str, str] | None = None) -> str:
    """Resolve API bearer token from CAD_API_TOKEN env var or configured token file."""
    environ = os.environ if env is None else env
    if environ.get("CAD_API_TOKEN"):
        return environ["CAD_API_TOKEN"].strip()
    c = load_config(env=environ) if cfg is None else cfg
    tf = Path(c["backend"].get("token_file", "~/.cad-daddy/api.token")).expanduser()
    if tf.is_file():
        try:
            return tf.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ""


_GIT_SHA_CACHE: str | None = None


def _git_sha_from_dotgit(root: Path) -> str:
    """Fallback pure-Python SHA reader when git is absent or refuses a network share (safe.directory)."""
    dotgit = root / ".git"
    if dotgit.is_file():
        line = dotgit.read_text(encoding="utf-8", errors="ignore").strip()
        if line.startswith("gitdir:"):
            dotgit = (root / line.split(":", 1)[1].strip()).resolve()
    head = dotgit / "HEAD"
    if not head.is_file():
        return "unknown"
    ref = head.read_text(encoding="utf-8", errors="ignore").strip()
    if ref.startswith("ref:"):
        ref_name = ref.split(":", 1)[1].strip()
        ref_file = dotgit / ref_name
        if ref_file.is_file():
            return ref_file.read_text(encoding="utf-8", errors="ignore").strip()[:12] or "unknown"
        packed = dotgit / "packed-refs"
        if packed.is_file():
            for ln in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not ln.startswith("#") and ln.endswith(" " + ref_name):
                    return ln.split()[0][:12]
        return "unknown"
    return ref[:12] if len(ref) >= 7 else "unknown"


def git_sha(repo_root: Path | None = None) -> str:
    """Return short git SHA of cad-daddy (or 'unknown' if outside git)."""
    global _GIT_SHA_CACHE
    if repo_root is None and _GIT_SHA_CACHE is not None:
        return _GIT_SHA_CACHE
    root = REPO_ROOT if repo_root is None else repo_root
    sha = "unknown"
    try:
        kwargs: dict[str, object] = {"text": True, "stderr": subprocess.DEVNULL, "timeout": 3}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        out = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "--short=12", "HEAD"],
            **kwargs,
        ).strip()
        if out:
            sha = out
    except Exception:
        pass
    if sha == "unknown":
        try:
            sha = _git_sha_from_dotgit(root)
        except OSError:
            sha = "unknown"
    if repo_root is None:
        _GIT_SHA_CACHE = sha
    return sha
