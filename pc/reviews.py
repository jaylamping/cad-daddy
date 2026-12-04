"""TandemCAD Schema 2 `.tandemcad/reviews/` reader & atomic writer for `cad review`.

Interoperates byte-for-byte with TandemCAD (desktop Tauri and browser/phone workspace mode):
  <workspace>/.tandemcad/reviews/<model-rel-path>.json

Rules enforced:
  - Uses an OS-held lock (fcntl.flock / msvcrt.locking) in the temp dir + atomic temp-rename so concurrent
    writers never corrupt or drop updates.
  - Agents may set status to `claimed`, `proposed`, or `suggested`, and append to `thread`.
  - Agents may NEVER set `fixed` or `wontfix` (only a human closes a comment in TandemCAD) and may never
    re-open a human-closed comment.
  - `propose` requires the model file to exist on disk (not a Git LFS pointer) and stamps its current SHA-256.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SEVERITIES = ("blocker", "major", "minor", "note")
CLOSED_STATUSES = frozenset({"fixed", "wontfix"})
AGENT_STATUSES = frozenset({"claimed", "proposed", "suggested"})
ALL_STATUSES = frozenset({"open", "claimed", "proposed", "suggested", "fixed", "wontfix"})
MODEL_EXTS = frozenset({".stl", ".step", ".stp", ".glb", ".gltf", ".3mf"})

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _iso_now() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _new_id() -> str:
    return f"c{int(time.time() * 1000):x}{secrets.token_hex(3)}"


def _thread_lock_for(key: str) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _review_lock(review_file: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """OS-held lock in temp dir so concurrent agents and TandemCAD never clobber a review file."""
    key = str(review_file.resolve())
    tlock = _thread_lock_for(key)
    deadline = time.monotonic() + timeout_s
    if not tlock.acquire(timeout=max(0.0, timeout_s)):
        raise TimeoutError(f"Timed out waiting for review lock ({review_file})")
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    lock_path = Path(tempfile.gettempdir()) / f"tandemcad-review-{digest}.lock"
    fh = None
    try:
        fh = open(lock_path, "a+b")
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for review lock {lock_path}") from None
                    time.sleep(0.02)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for review lock {lock_path}") from None
                    time.sleep(0.02)
        yield
    finally:
        if fh is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()
        tlock.release()


def resolve_model_rel(workspace: Path, model_path: str) -> str:
    """Normalize model_path to a workspace-relative POSIX path, rejecting traversal or hidden segments."""
    ws = workspace.resolve()
    raw = (model_path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("Model path must be non-empty.")
    p = Path(raw)
    if p.is_absolute():
        try:
            rel_p = p.resolve().relative_to(ws)
        except ValueError:
            raise ValueError(f"Model path {raw!r} is outside workspace {ws}") from None
        rel = rel_p.as_posix()
    else:
        norm = raw.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        segs = [s for s in norm.split("/") if s]
        if not segs or norm.startswith("/") or any(s in (".", "..") or s.startswith(".") for s in segs):
            raise ValueError(f"Invalid relative model path {raw!r}")
        rel = "/".join(segs)
    if Path(rel).suffix.lower() not in MODEL_EXTS:
        raise ValueError(f"Unsupported model extension for {rel!r}; expected one of {sorted(MODEL_EXTS)}")
    target = (ws / rel).resolve()
    if target != ws and ws not in target.parents:
        raise ValueError(f"Model path {raw!r} escapes workspace {ws}")
    return rel


def review_file_path(workspace: Path, rel: str) -> Path:
    ws = workspace.resolve()
    reviews_root = (ws / ".tandemcad" / "reviews").resolve()
    target = (reviews_root / f"{rel}.json").resolve()
    if reviews_root not in target.parents:
        raise ValueError(f"Review path escapes {reviews_root}")
    return target


def model_sha256(workspace: Path, rel: str) -> tuple[str | None, bool]:
    """Return (sha256_or_none, is_lfs_pointer) for the model file on disk."""
    p = workspace.resolve() / rel
    if not p.is_file():
        return None, False
    raw = p.read_bytes()
    if len(raw) < 512 and raw[:40].startswith(b"version https://git-lfs"):
        return None, True
    return hashlib.sha256(raw).hexdigest(), False


def _empty_doc(rel: str) -> dict[str, Any]:
    return {
        "schema": 2,
        "modelId": f"m{int(time.time() * 1000):x}{secrets.token_hex(2)}",
        "file": rel,
        "revisions": [],
        "version": 0,
        "comments": [],
    }


def _read_doc(rpath: Path, rel: str) -> dict[str, Any] | None:
    if not rpath.is_file():
        return None
    data = json.loads(rpath.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{rpath}: review JSON must be an object")
    if data.get("schema") != 2:
        data = {
            "schema": 2,
            "modelId": data.get("modelId") or f"m{secrets.token_hex(4)}",
            "file": data.get("file") or rel,
            "revisions": data.get("revisions") or [],
            "version": int(data.get("version") or 0),
            "comments": data.get("comments") or [],
        }
    return data


def _note_revision(doc: dict[str, Any], sha: str, size: int | None, now: str) -> None:
    revs = doc.setdefault("revisions", [])
    for r in revs:
        if isinstance(r, dict) and r.get("sha") == sha:
            if size is not None and r.get("size") is None:
                r["size"] = size
            return
    rec: dict[str, Any] = {"sha": sha, "seen": now}
    if size is not None:
        rec["size"] = size
    revs.append(rec)


def _write_doc_atomic(workspace: Path, rpath: Path, doc: dict[str, Any]) -> None:
    tandem_dir = workspace.resolve() / ".tandemcad"
    if not tandem_dir.exists():
        tandem_dir.mkdir(parents=True, exist_ok=True)
        (tandem_dir / ".gitignore").write_text("*\n", encoding="utf-8")
    rpath.parent.mkdir(parents=True, exist_ok=True)
    tmp = rpath.with_name(f".{rpath.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        for delay in (0.05, 0.1, 0.2, 0.4):
            try:
                os.replace(tmp, rpath)
                return
            except PermissionError:
                time.sleep(delay)
        os.replace(tmp, rpath)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _annotate_comments(doc: dict[str, Any], current_sha: str | None) -> list[dict[str, Any]]:
    out = []
    for c in doc.get("comments", []):
        if not isinstance(c, dict):
            continue
        item = dict(c)
        rev = str(c.get("rev") or "")
        item["stale"] = bool(rev and current_sha and rev != current_sha)
        out.append(item)
    return out


def list_reviews(workspace: Path, *, status_filter: str = "open") -> dict[str, Any]:
    """List review comments across <workspace>/.tandemcad/reviews/ with current SHA staleness."""
    ws = workspace.resolve()
    reviews_root = ws / ".tandemcad" / "reviews"
    if status_filter != "all" and status_filter not in ALL_STATUSES:
        raise ValueError(f"Unknown status filter {status_filter!r}; choose 'all' or one of {sorted(ALL_STATUSES)}")
    models_out: list[dict[str, Any]] = []
    if reviews_root.is_dir():
        for rf in sorted(reviews_root.rglob("*.json")):
            if rf.name.startswith("."):
                continue
            rel = rf.relative_to(reviews_root).as_posix()[:-5]
            try:
                doc = _read_doc(rf, rel)
            except (OSError, ValueError):
                continue
            if doc is None:
                continue
            cur_sha, is_lfs = model_sha256(ws, rel)
            comments = _annotate_comments(doc, cur_sha)
            if status_filter != "all":
                comments = [c for c in comments if c.get("status") == status_filter]
            models_out.append(
                {
                    "file": rel,
                    "model_exists": (ws / rel).is_file(),
                    "is_lfs_pointer": is_lfs,
                    "current_sha": cur_sha,
                    "version": doc.get("version", 0),
                    "total_comments": len(doc.get("comments", [])),
                    "matching_comments": comments,
                }
            )
    total_matching = sum(len(m["matching_comments"]) for m in models_out)
    return {
        "workspace": str(ws),
        "status_filter": status_filter,
        "review_files": len(models_out),
        "matching_count": total_matching,
        "models": models_out,
    }


def show_review(workspace: Path, model_path: str) -> dict[str, Any]:
    ws = workspace.resolve()
    rel = resolve_model_rel(ws, model_path)
    rpath = review_file_path(ws, rel)
    doc = _read_doc(rpath, rel)
    if doc is None:
        raise FileNotFoundError(f"No TandemCAD review file found for {rel!r} ({rpath})")
    cur_sha, is_lfs = model_sha256(ws, rel)
    return {
        "workspace": str(ws),
        "file": rel,
        "review_file": str(rpath),
        "current_sha": cur_sha,
        "is_lfs_pointer": is_lfs,
        "version": doc.get("version", 0),
        "modelId": doc.get("modelId", ""),
        "comments": _annotate_comments(doc, cur_sha),
    }


def _find_comment(doc: dict[str, Any], comment_id: str) -> dict[str, Any]:
    for c in doc.get("comments", []):
        if isinstance(c, dict) and c.get("id") == comment_id:
            return c
    raise FileNotFoundError(f"Comment {comment_id!r} not found in {doc.get('file')}")


def claim_comment(workspace: Path, model_path: str, comment_id: str, *, by: str) -> dict[str, Any]:
    if not by.strip():
        raise ValueError("--by is required")
    ws = workspace.resolve()
    rel = resolve_model_rel(ws, model_path)
    rpath = review_file_path(ws, rel)
    with _review_lock(rpath):
        doc = _read_doc(rpath, rel)
        if doc is None:
            raise FileNotFoundError(f"No TandemCAD review file found for {rel!r}")
        c = _find_comment(doc, comment_id)
        if c.get("status") in CLOSED_STATUSES:
            raise ValueError(f"Comment {comment_id!r} is already closed ({c['status']}); only a person may reopen it.")
        now = _iso_now()
        c["status"] = "claimed"
        c["claim"] = {"by": by.strip(), "at": now}
        c["updated"] = now
        doc["version"] = int(doc.get("version") or 0) + 1
        _write_doc_atomic(ws, rpath, doc)
        return {"file": rel, "version": doc["version"], "comment": c}


def reply_comment(workspace: Path, model_path: str, comment_id: str, *, by: str, text: str) -> dict[str, Any]:
    if not by.strip() or not text.strip():
        raise ValueError("--by and --text are required")
    ws = workspace.resolve()
    rel = resolve_model_rel(ws, model_path)
    rpath = review_file_path(ws, rel)
    cur_sha, _ = model_sha256(ws, rel)
    with _review_lock(rpath):
        doc = _read_doc(rpath, rel)
        if doc is None:
            raise FileNotFoundError(f"No TandemCAD review file found for {rel!r}")
        c = _find_comment(doc, comment_id)
        now = _iso_now()
        entry: dict[str, Any] = {"by": by.strip(), "at": now, "text": text.strip()}
        if cur_sha:
            entry["rev"] = cur_sha
        c.setdefault("thread", []).append(entry)
        c["updated"] = now
        doc["version"] = int(doc.get("version") or 0) + 1
        _write_doc_atomic(ws, rpath, doc)
        return {"file": rel, "version": doc["version"], "comment": c}


def propose_fix(workspace: Path, model_path: str, comment_id: str, *, by: str, note: str = "") -> dict[str, Any]:
    if not by.strip():
        raise ValueError("--by is required")
    ws = workspace.resolve()
    rel = resolve_model_rel(ws, model_path)
    cur_sha, is_lfs = model_sha256(ws, rel)
    if is_lfs:
        raise ValueError(f"{rel} is a Git LFS pointer, not real model bytes; pull or re-export first.")
    if not cur_sha:
        raise FileNotFoundError(f"Model file not found on disk: {ws / rel}")
    size = (ws / rel).stat().st_size
    rpath = review_file_path(ws, rel)
    with _review_lock(rpath):
        doc = _read_doc(rpath, rel)
        if doc is None:
            raise FileNotFoundError(f"No TandemCAD review file found for {rel!r}")
        c = _find_comment(doc, comment_id)
        if c.get("status") in CLOSED_STATUSES:
            raise ValueError(f"Comment {comment_id!r} is already closed ({c['status']}); only a person may change it.")
        now = _iso_now()
        c["status"] = "proposed"
        prop: dict[str, Any] = {"by": by.strip(), "at": now, "rev": cur_sha}
        if note.strip():
            prop["note"] = note.strip()
        c["proposal"] = prop
        c["updated"] = now
        _note_revision(doc, cur_sha, size, now)
        doc["version"] = int(doc.get("version") or 0) + 1
        _write_doc_atomic(ws, rpath, doc)
        return {"file": rel, "version": doc["version"], "rev": cur_sha, "comment": c}


def _parse_vec3(raw: str, label: str) -> list[float]:
    parts = [s.strip() for s in raw.split(",")]
    if len(parts) != 3:
        raise ValueError(f"{label} must be 3 comma-separated numbers (x,y,z), got {raw!r}")
    vals = [float(x) for x in parts]
    if not all(math.isfinite(v) for v in vals):
        raise ValueError(f"{label} values must be finite, got {raw!r}")
    return [round(v, 3) for v in vals]


def suggest_comment(
    workspace: Path,
    model_path: str,
    *,
    part: str,
    p: str,
    n: str = "0,0,1",
    severity: str = "major",
    text: str,
    fix: str = "",
    agent: str,
    model_name: str = "",
) -> dict[str, Any]:
    if severity not in SEVERITIES:
        raise ValueError(f"Invalid severity {severity!r}; choose from {SEVERITIES}")
    if not part.strip() or not text.strip() or not agent.strip():
        raise ValueError("--part, --text, and --agent are required")
    pt = _parse_vec3(p, "--p")
    nm = _parse_vec3(n, "--n")
    ws = workspace.resolve()
    rel = resolve_model_rel(ws, model_path)
    cur_sha, is_lfs = model_sha256(ws, rel)
    if is_lfs:
        raise ValueError(f"{rel} is a Git LFS pointer, not real model bytes.")
    if not cur_sha:
        raise FileNotFoundError(f"Model file not found on disk: {ws / rel}")
    size = (ws / rel).stat().st_size
    rpath = review_file_path(ws, rel)
    with _review_lock(rpath):
        doc = _read_doc(rpath, rel) or _empty_doc(rel)
        now = _iso_now()
        source: dict[str, Any] = {"agent": agent.strip()}
        if model_name.strip():
            source["model"] = model_name.strip()
        comment: dict[str, Any] = {
            "id": _new_id(),
            "part": part.strip(),
            "anchor": {"p": pt, "n": nm},
            "severity": severity,
            "text": text.strip(),
            "status": "suggested",
            "author": agent.strip(),
            "created": now,
            "updated": now,
            "rev": cur_sha,
            "source": source,
        }
        if fix.strip():
            comment["fix"] = fix.strip()
        doc.setdefault("comments", []).append(comment)
        _note_revision(doc, cur_sha, size, now)
        doc["version"] = int(doc.get("version") or 0) + 1
        _write_doc_atomic(ws, rpath, doc)
        return {"file": rel, "version": doc["version"], "comment": comment}
