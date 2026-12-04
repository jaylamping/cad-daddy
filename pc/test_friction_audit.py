"""Fast unit tests for pc/friction.py, pc/daily_audit.py, and `cad friction` / `cad audit` CLI."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_PC_DIR = Path(__file__).resolve().parent
if str(_PC_DIR) not in sys.path:
    sys.path.insert(0, str(_PC_DIR))

import cli  # noqa: E402
import daily_audit  # noqa: E402
import friction  # noqa: E402


def _append_jsonl(path: Path, lines: list[dict | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for item in lines:
            if isinstance(item, str):
                f.write(item)
            else:
                f.write(json.dumps(item, sort_keys=True) + "\n")


def test_friction_detects_faults_regressions_stalls_orphans_leases_and_torn_lines(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    leases_dir = tmp_path / "leases"
    now = 1_800_000_000.0
    t_base = now - 3 * 86400.0  # 3 days ago (baseline window)
    t_win = now - 600.0         # 10 min ago (active 24h window)

    events: list[dict | str] = [
        # Baseline: 3 fast runs of selftest.py (~10s) + 1 known failure kind
        {"ts": t_base, "event": "job_finished", "job_id": "b1", "script": r"Z:\code\solidworks\selftest.py", "status": "succeeded", "duration_s": 10.0, "cad_daddy_sha": "aaa111"},
        {"ts": t_base + 60, "event": "job_finished", "job_id": "b2", "script": r"Z:\code\solidworks\selftest.py", "status": "succeeded", "duration_s": 10.2, "cad_daddy_sha": "aaa111"},
        {"ts": t_base + 120, "event": "job_finished", "job_id": "b3", "script": r"Z:\code\solidworks\selftest.py", "status": "succeeded", "duration_s": 9.8, "cad_daddy_sha": "aaa111"},
        {"ts": t_base + 180, "event": "job_finished", "job_id": "b4", "script": r"Z:\code\solidworks\model.py", "status": "failed", "exit_code": 1, "error": "Failed: Fillet1: radius 3.5 mm too large", "cad_daddy_sha": "aaa111"},
        # Active window: duration regression (25s vs 10s), recurring kind, new kind, lost job, stall, orphan, torn line
        {"ts": t_win, "event": "job_finished", "job_id": "w1", "script": r"Z:\code\solidworks\selftest.py", "status": "succeeded", "duration_s": 25.0, "cad_daddy_sha": "bbb222"},
        {"ts": t_win + 10, "event": "job_finished", "job_id": "w2", "script": r"Z:\code\solidworks\model.py", "status": "failed", "exit_code": 1, "error": "Failed: Chamfer9: radius 8.0 mm too large", "cad_daddy_sha": "bbb222"},
        {"ts": t_win + 20, "event": "job_finished", "job_id": "w3", "script": r"Z:\code\solidworks\fea.py", "status": "failed", "exit_code": 1, "error": "RuntimeError: Welcome dialog refused to close", "stall_files": ["C:\\Temp\\stall_1.txt"], "cad_daddy_sha": "bbb222"},
        {"ts": t_win + 30, "event": "job_finished", "job_id": "w4", "script": r"Z:\code\solidworks\fea.py", "status": "lost", "error": "runner pid 1234 exited unexpectedly", "cad_daddy_sha": "bbb222"},
        {"ts": t_win + 40, "event": "job_submitted", "job_id": "w_orphan", "script": r"Z:\code\solidworks\selftest.py", "cad_daddy_sha": "bbb222"},
        '{"ts": 1800000000, "event": "torn_line"\n',  # malformed JSON line
    ]
    _append_jsonl(logs_dir / "events.jsonl", events)

    # Queued manifest for the orphaned submission + manifest-only launch failure (no job_finished event)
    orphan_mf = logs_dir / "jobs" / "w_orphan" / "manifest.json"
    orphan_mf.parent.mkdir(parents=True, exist_ok=True)
    orphan_mf.write_text(json.dumps({"job_id": "w_orphan", "status": "queued", "created_at": t_win + 40}), encoding="utf-8")

    launch_mf = logs_dir / "jobs" / "w_launch_fail" / "manifest.json"
    launch_mf.parent.mkdir(parents=True, exist_ok=True)
    launch_mf.write_text(
        json.dumps(
            {
                "job_id": "w_launch_fail",
                "status": "failed",
                "script": r"Z:\code\solidworks\selftest.py",
                "error": "failed to launch guest runner: prlctl exit 2",
                "created_at": t_win + 50,
                "cad_daddy_sha": "bbb222",
            }
        ),
        encoding="utf-8",
    )

    # Lease history: forced release + expired prune
    _append_jsonl(
        leases_dir / "lease-history.jsonl",
        [
            {"ts": t_win, "event": "acquire", "lease_id": "l1"},
            {"ts": t_win + 5, "event": "release", "lease_id": "l1", "forced": True},
            {"ts": t_win + 10, "event": "prune", "lease_id": "l2"},
        ],
    )

    rep = friction.analyze_friction(logs_dir=logs_dir, leases_dir=leases_dir, until_ts=now, since_hours=24.0)
    assert rep["ok"] is True
    assert rep["actionable"] is True
    assert rep["new_activity"] is True
    assert rep["cad_daddy_shas"] == ["bbb222"]
    assert rep["jobs"]["succeeded"] == 1
    assert rep["jobs"]["failed"] == 3
    assert rep["jobs"]["lost"] == 1
    assert rep["jobs"]["orphaned"] == 1
    assert rep["jobs"]["stalls"] == 1
    assert rep["leases"]["forced_releases"] == 1
    assert rep["leases"]["pruned_expired"] == 1

    cats = {f["category"] for f in rep["findings"]}
    assert {
        "job_failure",
        "job_lost",
        "stall_detected",
        "orphaned_submission",
        "duration_regression",
        "lease_forced_release",
        "lease_expired",
        "log_corruption",
    } <= cats

    # New vs recurring failure classification via sw_watch.kind()
    fail_findings = [f for f in rep["findings"] if f["category"] == "job_failure"]
    assert any(f["is_new"] and "Welcome dialog" in f["example"] for f in fail_findings)
    assert any((not f["is_new"]) and "Chamfer9" in f["example"] for f in fail_findings)


def test_daily_audit_watermark_quiet_clock_skew_rotation_and_orphan_boundary(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    leases_dir = tmp_path / "leases"
    wm = logs_dir / ".audit_watermark.json"
    t1 = 1_800_000_000.0

    # Job submitted 30s before t1 (inside 120s orphan grace during audit #1) + 1 ok job
    _append_jsonl(
        logs_dir / "events.jsonl",
        [
            {"ts": t1 - 100, "event": "job_finished", "job_id": "ok1", "script": "a.py", "status": "succeeded", "duration_s": 2.0, "cad_daddy_sha": "sha1"},
            {"ts": t1 - 30, "event": "job_submitted", "job_id": "late_orphan", "script": "b.py", "cad_daddy_sha": "sha1"},
        ],
    )

    # Dry run does NOT advance watermark
    r_dry = daily_audit.run_daily_audit(logs_dir=logs_dir, leases_dir=leases_dir, watermark_file=wm, dry_run=True, now=t1)
    assert r_dry["first_run"] is True
    assert r_dry["watermark_advanced"] is False
    assert r_dry["actionable"] is False
    assert not wm.exists()

    # Real run #1 advances watermark
    r1 = daily_audit.run_daily_audit(logs_dir=logs_dir, leases_dir=leases_dir, watermark_file=wm, dry_run=False, now=t1)
    assert r1["watermark_advanced"] is True
    assert r1["actionable"] is False
    assert wm.exists()

    # Quiet check 10s later: zero new bytes, late_orphan still inside grace -> quiet
    r2 = daily_audit.run_daily_audit(logs_dir=logs_dir, leases_dir=leases_dir, watermark_file=wm, dry_run=False, now=t1 + 10.0)
    assert r2["first_run"] is False
    assert r2["new_activity"] is False
    assert r2["actionable"] is False

    # 300s later: late_orphan crossed ORPHAN_GRACE_S -> caught!
    # Also append a clock-skewed event with ts BEFORE t1 + 10 (guest clock behind host) -> still caught via byte offset!
    _append_jsonl(
        logs_dir / "events.jsonl",
        [
            {"ts": t1 + 5.0, "event": "job_finished", "job_id": "skew_fail", "script": "c.py", "status": "failed", "exit_code": 2, "error": "COM ```injection``` fault", "cad_daddy_sha": "sha2"},
        ],
    )
    r3 = daily_audit.run_daily_audit(logs_dir=logs_dir, leases_dir=leases_dir, watermark_file=wm, dry_run=False, now=t1 + 300.0)
    assert r3["new_activity"] is True
    assert r3["actionable"] is True
    cats = {f["category"] for f in r3["findings"]}
    assert "job_failure" in cats
    assert "orphaned_submission" in cats
    # Sanitized markdown neutralizes triple backticks from untrusted error text
    assert "```" not in r3["brief_markdown"]
    assert "skew_fail" in r3["brief_markdown"]

    # Log truncation / rotation resets byte offset cleanly
    (logs_dir / "events.jsonl").write_text(
        json.dumps({"ts": t1 + 400.0, "event": "job_finished", "job_id": "rot1", "script": "d.py", "status": "failed", "error": "after rotation", "cad_daddy_sha": "sha3"}) + "\n",
        encoding="utf-8",
    )
    r4 = daily_audit.run_daily_audit(logs_dir=logs_dir, leases_dir=leases_dir, watermark_file=wm, dry_run=False, now=t1 + 450.0)
    assert r4["actionable"] is True
    assert any(f["category"] == "job_failure" and "after rotation" in f["example"] for f in r4["findings"])


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink check")
def test_symlinked_events_and_watermark_rejected(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    outside = tmp_path / "outside.jsonl"
    outside.write_text(json.dumps({"ts": 1_800_000_000.0, "event": "job_finished", "job_id": "x", "status": "failed", "error": "secret"}) + "\n", encoding="utf-8")
    (logs_dir / "events.jsonl").symlink_to(outside)

    rep = friction.analyze_friction(logs_dir=logs_dir, until_ts=1_800_000_010.0)
    assert rep["actionable"] is False
    assert rep["jobs"]["failed"] == 0

    outside_wm = tmp_path / "outside_wm.json"
    wm_link = logs_dir / ".audit_watermark.json"
    wm_link.symlink_to(outside_wm)
    with pytest.raises(ValueError, match="symlink"):
        daily_audit.run_daily_audit(logs_dir=logs_dir, watermark_file=wm_link)


def test_cli_friction_and_audit_fail_on_findings_and_write_brief(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    logs_dir = tmp_path / "logs"
    leases_dir = tmp_path / "leases"
    logs_dir.mkdir()
    leases_dir.mkdir()
    brief = tmp_path / "audit-brief.md"

    # Quiet directory -> exit 0 even with --fail-on-findings
    rc = cli.main(["friction", "--logs-dir", str(logs_dir), "--leases-dir", str(leases_dir), "--fail-on-findings", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["actionable"] is False

    # Add a recent failure -> exit 1 with --fail-on-findings and writes brief
    import time as _time
    _append_jsonl(
        logs_dir / "events.jsonl",
        [{"ts": _time.time() - 5.0, "event": "job_finished", "job_id": "cli-fail-1", "script": "part.py", "status": "failed", "exit_code": 1, "error": "Rebuild failed"}],
    )
    rc2 = cli.main([
        "audit",
        "--logs-dir", str(logs_dir),
        "--leases-dir", str(leases_dir),
        "--dry-run",
        "--fail-on-findings",
        "--write-brief", str(brief),
        "--json",
    ])
    assert rc2 == 1
    out2 = json.loads(capsys.readouterr().out)
    assert out2["actionable"] is True
    assert out2["brief_written"] == str(brief)
    assert brief.exists()
    assert "cli-fail-1" in brief.read_text(encoding="utf-8")
