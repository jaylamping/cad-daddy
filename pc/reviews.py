"""TandemCAD Schema 2 `.tandemcad/reviews/` reader & atomic writer for `cad review`.

Interoperates byte-for-byte with TandemCAD (desktop Tauri and browser/phone workspace mode):
  <workspace>/.tandemcad/reviews/<model-rel-path>.json

Rules enforced:
  - Uses the shared cross-process O_EXCL sidecar lock (`<review_file>.lock`, 30s stale recovery, owner-token
    verified unlink) also used by TandemCAD's Node workspace server and Tauri Rust backend.
  - Rejects symlinks anywhere along `.tandemcad`, `.tandemcad/reviews`, or model paths.
  - Filters `deleted[]` tombstones on read and refuses mutations on deleted or human-closed comments.
  - Agents may set status to `claimed`, `proposed`, or `suggested`, and append to `thread`.
  - Agents may NEVER set `fixed` or `wontfix` (only a human closes a comment in TandemCAD) and may never
    steal another agent's active claim.
  - `propose` requires the model file to exist on disk (not a Git LFS pointer) and stamps its current SHA-256.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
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
LOCK_STALE_S = 30.0
DEFAULT_AGENT_GUIDE = (
    "# TandemCAD reviews\n\n"
    "Reviews live at `.tandemcad/reviews/<model-path>.json` (schema 2).\n"
    "Agents may set `claimed`, `proposed`, or `suggested`; only a person sets `fixed` or `wontfix`.\n"
)


class ReviewConflictError(ValueError):
    """Raised on lock contention or attempting to claim a pin already claimed by another agent."""


def _iso_now() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _new_id() -> str:
    return f"c{int(time.time() * 1000):x}{secrets.token_hex(3)}"


def _assert_no_symlinks(root: Path, rel_segments: list[str]) -> None:
    """Walk each component below root and reject any symlink (existing directories or leaf)."""
    cur = root
    for seg in rel_segments:
        cur = cur / seg
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink component in workspace path: {cur}")
        if not cur.exists():
            break


@contextmanager
def _review_lock(workspace: Path, review_file: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Shared cross-process O_EXCL sidecar lock (`<review_file>.lock`) matching Node & Rust TandemCAD.

    Stale-lock recovery is serialized behind an exclusive `<review_file>.lock.reclaim` guard with
    single-fd fstat and rejects symlinked lock files.
    """
    ws = workspace.resolve()
    rel_segs = list(review_file.relative_to(ws).parts)
    _assert_no_symlinks(ws, rel_segs)
    review_file.parent.mkdir(parents=True, exist_ok=True)
    if ws not in review_file.parent.resolve().parents and review_file.parent.resolve() != ws:
        raise ValueError(f"Review parent directory escapes workspace {ws}")

    lock_path = review_file.with_name(f"{review_file.name}.lock")
    reclaim_path = review_file.with_name(f"{review_file.name}.lock.reclaim")
    if lock_path.is_symlink() or reclaim_path.is_symlink():
        raise ValueError(f"Refusing symlinked review lock {lock_path}")

    token = f"{os.getpid()}:{secrets.token_hex(8)}"
    deadline = time.monotonic() + timeout_s

    def _create_lock() -> bool:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, f"{token}\n{time.time():.3f}\n".encode("utf-8"))
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            return False

    while True:
        if _create_lock():
            break
        if lock_path.is_symlink():
            raise ValueError(f"Refusing symlinked review lock {lock_path}")
        acquired_via_reclaim = False
        try:
            rfd = os.open(reclaim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(rfd)
            try:
                is_stale = False
                try:
                    lfd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    try:
                        st = os.fstat(lfd)
                        is_stale = (time.time() - st.st_mtime) > LOCK_STALE_S
                    finally:
                        os.close(lfd)
                except OSError:
                    pass
                if is_stale:
                    try:
                        lock_path.unlink()
                    except OSError:
                        pass
                    acquired_via_reclaim = _create_lock()
            finally:
                try:
                    reclaim_path.unlink()
                except OSError:
                    pass
        except FileExistsError:
            try:
                if (time.time() - reclaim_path.stat().st_mtime) > LOCK_STALE_S * 2:
                    reclaim_path.unlink()
            except OSError:
                pass
        if acquired_via_reclaim:
            break
        if time.monotonic() >= deadline:
            raise ReviewConflictError(f"Timed out waiting for review lock {lock_path}") from None
        time.sleep(0.025)
    try:
        yield
    finally:
        try:
            lines = lock_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if lines and lines[0] == token:
                lock_path.unlink()
        except OSError:
            pass


def resolve_model_rel(workspace: Path, model_path: str) -> str:
    """Normalize model_path to a workspace-relative POSIX path, rejecting traversal, hidden segments, and symlinks."""
    ws = workspace.resolve()
    raw = (model_path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("Model path must be non-empty.")
    p = Path(raw)
    if p.is_absolute():
        # Check relative segments BEFORE resolving symlinks so an absolute symlink inside the workspace is rejected.
        rel_p: Path | None = None
        for base in (workspace, ws):
            try:
                rel_p = p.relative_to(base)
                break
            except ValueError:
                continue
        if rel_p is None:
            # Allow canonicalized alias prefixes (e.g. /var -> /private/var on macOS) only if leaf itself is not a symlink.
            if p.is_symlink():
                raise ValueError(f"Symlink model path rejected: {raw!r}")
            try:
                rel_p = p.resolve().relative_to(ws)
            except ValueError:
                raise ValueError(f"Model path {raw!r} is outside workspace {ws}") from None
        segs = list(rel_p.parts)
        if not segs or any(s in (".", "..") or s.startswith(".") for s in segs):
            raise ValueError(f"Invalid model path {raw!r}")
        _assert_no_symlinks(ws, segs)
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
    _assert_no_symlinks(ws, segs)
    target = (ws / rel).resolve()
    if target != ws and ws not in target.parents:
        raise ValueError(f"Model path {raw!r} escapes workspace {ws}")
    return rel


def review_file_path(workspace: Path, rel: str) -> Path:
    """Return `<workspace>/.tandemcad/reviews/<rel>.json`, rejecting any symlink component along the way."""
    ws = workspace.resolve()
    segs = [".tandemcad", "reviews", *rel.split("/")]
    segs[-1] = f"{segs[-1]}.json"
    _assert_no_symlinks(ws, segs)
    unres = ws.joinpath(*segs)
    resolved = unres.resolve()
    if ws not in resolved.parents:
        raise ValueError(f"Review path {unres} escapes workspace {ws}")
    return unres


def model_sha256(workspace: Path, rel: str) -> tuple[str | None, bool]:
    """Return (sha256_or_none, is_lfs_pointer) for the model file on disk using chunked streaming reads."""
    ws = workspace.resolve()
    _assert_no_symlinks(ws, rel.split("/"))
    p = ws / rel
    if not p.is_file():
        return None, False
    size = p.stat().st_size
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        first = fh.read(65536)
        if size < 512 and first[:40].startswith(b"version https://git-lfs"):
            return None, True
        h.update(first)
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), False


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
    schema = data.get("schema")
    if schema == 1:
        comments = [c for c in (data.get("comments") or []) if isinstance(c, dict) and c.get("id")]
        seen_revs: dict[str, dict[str, Any]] = {}
        for c in comments:
            rev = str(c.get("rev") or "")
            if rev and rev not in seen_revs:
                seen_revs[rev] = {"sha": rev, "seen": str(c.get("created") or _iso_now())}
        return {
            "schema": 2,
            "modelId": data.get("modelId") or f"m{secrets.token_hex(4)}",
            "file": data.get("file") or rel,
            "revisions": list(seen_revs.values()),
            "version": int(data.get("version") or 0),
            "comments": comments,
        }
    if schema != 2:
        raise ValueError(f"{rpath}: unsupported TandemCAD review schema {schema!r}")
    deleted = [x for x in (data.get("deleted") or []) if isinstance(x, str)]
    gone = set(deleted)
    out = dict(data)
    out["comments"] = [c for c in (data.get("comments") or []) if isinstance(c, dict) and c.get("id") not in gone]
    if deleted:
        out["deleted"] = list(dict.fromkeys(deleted))
    return out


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
    ws = workspace.resolve()
    tandem_dir = ws / ".tandemcad"
    if tandem_dir.is_symlink():
        raise ValueError(f"Refusing symlinked .tandemcad directory: {tandem_dir}")
    tandem_dir.mkdir(parents=True, exist_ok=True)
    gi = tandem_dir / ".gitignore"
    if not gi.exists():
        gi.write_text("*\n", encoding="utf-8")
    ag = tandem_dir / "AGENTS.md"
    if not ag.exists():
        ag.write_text(DEFAULT_AGENT_GUIDE, encoding="utf-8")
    rpath.parent.mkdir(parents=True, exist_ok=True)
    if ws not in rpath.parent.resolve().parents:
        raise ValueError(f"Review parent directory escapes workspace {ws}")
    tmp = rpath.with_name(f".{rpath.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        try:
            os.write(fd, (json.dumps(doc, indent=2) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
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
    gone = set(doc.get("deleted") or [])
    out = []
    for c in doc.get("comments", []):
        if not isinstance(c, dict) or c.get("id") in gone:
            continue
        item = dict(c)
        rev = str(c.get("rev") or "")
        item["stale"] = bool(rev and current_sha and rev != current_sha)
        out.append(item)
    return out


def list_reviews(workspace: Path, *, status_filter: str = "open") -> dict[str, Any]:
    """List review comments across <workspace>/.tandemcad/reviews/ with current SHA staleness."""
    ws = workspace.resolve()
    if status_filter != "all" and status_filter not in ALL_STATUSES:
        raise ValueError(f"Unknown status filter {status_filter!r}; choose 'all' or one of {sorted(ALL_STATUSES)}")
    tandem_dir = ws / ".tandemcad"
    reviews_root = tandem_dir / "reviews"
    if tandem_dir.is_symlink() or reviews_root.is_symlink():
        raise ValueError("Refusing symlinked .tandemcad/reviews directory.")
    models_out: list[dict[str, Any]] = []
    if reviews_root.is_dir():
        for rf in sorted(reviews_root.rglob("*.json")):
            if rf.name.startswith(".") or rf.is_symlink():
                continue
            raw_rel = rf.relative_to(reviews_root).as_posix()[:-5]
            try:
                rel = resolve_model_rel(ws, raw_rel)
                _assert_no_symlinks(ws, [".tandemcad", "reviews", *rf.relative_to(reviews_root).parts])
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
    if comment_id in set(doc.get("deleted") or []):
        raise FileNotFoundError(f"Comment {comment_id!r} was deleted in {doc.get('file')}")
    for c in doc.get("comments", []):
        if isinstance(c, dict) and c.get("id") == comment_id:
            return c
    raise FileNotFoundError(f"Comment {comment_id!r} not found in {doc.get('file')}")


def claim_comment(workspace: Path, model_path: str, comment_id: str, *, by: str) -> dict[str, Any]:
    claimant = by.strip()
    if not claimant:
        raise ValueError("--by is required")
    ws = workspace.resolve()
    rel = resolve_model_rel(ws, model_path)
    rpath = review_file_path(ws, rel)
    with _review_lock(ws, rpath):
        doc = _read_doc(rpath, rel)
        if doc is None:
            raise FileNotFoundError(f"No TandemCAD review file found for {rel!r}")
        c = _find_comment(doc, comment_id)
        if c.get("status") in CLOSED_STATUSES:
            raise ValueError(f"Comment {comment_id!r} is already closed ({c['status']}); only a person may reopen it.")
        if c.get("status") == "claimed":
            existing_by = str((c.get("claim") or {}).get("by") or "")
            if existing_by and existing_by != claimant:
                raise ReviewConflictError(f"Comment {comment_id!r} is already claimed by {existing_by!r}.")
            return {"file": rel, "version": doc.get("version", 0), "comment": c}
        now = _iso_now()
        c["status"] = "claimed"
        c["claim"] = {"by": claimant, "at": now}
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
    with _review_lock(ws, rpath):
        doc = _read_doc(rpath, rel)
        if doc is None:
            raise FileNotFoundError(f"No TandemCAD review file found for {rel!r}")
        c = _find_comment(doc, comment_id)
        now = _iso_now()
        entry: dict[str, Any] = {"by": by.strip(), "at": now, "text": text.strip()}
        if cur_sha:
            entry["rev"] = cur_sha
        c.setdefault("thread", []).append(entry)
        # Never overwrite `updated` on a human-closed (fixed/wontfix) pin; mergeDocs still unions thread[].
        if c.get("status") not in CLOSED_STATUSES:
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
    with _review_lock(ws, rpath):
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
    with _review_lock(ws, rpath):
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
