"""Fast unit tests for TandemCAD Schema 2 `cad review` CLI integration."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import cli
import reviews


def _write_tandemcad_review(ws: Path, rel: str, sha: str) -> Path:
    rpath = ws / ".tandemcad" / "reviews" / f"{rel}.json"
    rpath.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema": 2,
        "modelId": "m_bracket",
        "file": rel,
        "revisions": [{"sha": sha, "seen": "2026-12-04T00:00:00Z"}],
        "version": 1,
        "comments": [
            {
                "id": "pin1",
                "part": "bracket",
                "anchor": {"p": [12.5, -4.0, 8.2], "n": [0.0, 0.0, 1.0]},
                "severity": "major",
                "text": "Layer delamination at overhang corner",
                "fix": "Add 2 mm fillet",
                "status": "open",
                "author": "Joey",
                "created": "2026-12-04T00:00:00Z",
                "updated": "2026-12-04T00:00:00Z",
                "rev": sha,
            },
            {
                "id": "pin_closed",
                "part": "bracket",
                "anchor": {"p": [0.0, 0.0, 0.0], "n": [1.0, 0.0, 0.0]},
                "severity": "note",
                "text": "Already verified",
                "status": "fixed",
                "author": "Joey",
                "created": "2026-12-04T00:00:00Z",
                "updated": "2026-12-04T00:00:00Z",
                "rev": sha,
            },
        ],
    }
    rpath.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return rpath


def test_review_list_claim_reply_propose_suggest_and_closed_guard(tmp_path: Path, capsys):
    rel = "cad/exports/arm/bracket.stl"
    model = tmp_path / rel
    model.parent.mkdir(parents=True)
    v1_bytes = b"solid bracket_v1\nendsolid bracket_v1\n"
    model.write_bytes(v1_bytes)
    sha_v1 = hashlib.sha256(v1_bytes).hexdigest()
    _write_tandemcad_review(tmp_path, rel, sha_v1)

    # 1. List open pins via CLI --json
    assert cli.main(["review", "list", "--workspace", str(tmp_path), "--status", "open", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["matching_count"] == 1
    assert listed["models"][0]["matching_comments"][0]["id"] == "pin1"
    assert listed["models"][0]["matching_comments"][0]["stale"] is False

    # 2. Claim & reply
    assert cli.main(["review", "claim", rel, "pin1", "--by", "agent-1", "--workspace", str(tmp_path), "--json"]) == 0
    claimed = json.loads(capsys.readouterr().out)
    assert claimed["comment"]["status"] == "claimed"
    assert claimed["version"] == 2

    assert cli.main(["review", "reply", rel, "pin1", "--by", "agent-1", "--text", "Adding R2 fillet", "--workspace", str(tmp_path), "--json"]) == 0
    replied = json.loads(capsys.readouterr().out)
    assert len(replied["comment"]["thread"]) == 1

    # 3. Model is re-exported -> old pin is detected stale, propose stamps new SHA
    v2_bytes = b"solid bracket_v2_filleted\nendsolid bracket_v2_filleted\n"
    model.write_bytes(v2_bytes)
    sha_v2 = hashlib.sha256(v2_bytes).hexdigest()

    shown = reviews.show_review(tmp_path, rel)
    assert shown["comments"][0]["stale"] is True

    assert cli.main(["review", "propose", rel, "pin1", "--by", "agent-1", "--note", "Added R2 fillet", "--workspace", str(tmp_path), "--json"]) == 0
    proposed = json.loads(capsys.readouterr().out)
    assert proposed["comment"]["status"] == "proposed"
    assert proposed["comment"]["proposal"]["rev"] == sha_v2

    # 4. Suggest new agent finding
    assert cli.main([
        "review", "suggest", rel, "--part", "bracket", "--p", "5,10,2", "--n", "0,1,0",
        "--severity", "minor", "--text", "Sharp inner corner", "--agent", "agent-1",
        "--model-name", "gemini-4-neon", "--workspace", str(tmp_path), "--json",
    ]) == 0
    suggested = json.loads(capsys.readouterr().out)
    assert suggested["comment"]["status"] == "suggested"
    assert suggested["comment"]["anchor"]["p"] == [5.0, 10.0, 2.0]

    # 5. Agents MUST NOT reopen or overwrite human-closed comments
    with pytest.raises(ValueError, match="already closed"):
        reviews.claim_comment(tmp_path, rel, "pin_closed", by="agent-1")
    with pytest.raises(ValueError, match="already closed"):
        reviews.propose_fix(tmp_path, rel, "pin_closed", by="agent-1", note="nope")


def test_review_rejects_traversal_and_lfs_pointer_on_propose(tmp_path: Path):
    with pytest.raises(ValueError, match="Invalid relative model path"):
        reviews.resolve_model_rel(tmp_path, "../escape.stl")

    rel = "cad/exports/arm/lfs.stl"
    p = tmp_path / rel
    p.parent.mkdir(parents=True)
    p.write_text("version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 99\n", encoding="utf-8")
    _write_tandemcad_review(tmp_path, rel, "a" * 64)
    with pytest.raises(ValueError, match="Git LFS pointer"):
        reviews.propose_fix(tmp_path, rel, "pin1", by="agent-1")
