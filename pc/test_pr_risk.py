"""Unit tests for scripts/classify_pr_risk.py deterministic PR risk classifier."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import classify_pr_risk as cpr  # noqa: E402


def _ns(path: str, status: str = "M", old_path: str | None = None) -> dict[str, str]:
    return {"status": status, "old_path": old_path or path, "path": path}


def _num(path: str, add: int = 10, delete: int = 2, binary: bool = False) -> dict[str, object]:
    return {"path": path, "additions": add, "deletions": delete, "binary": binary}


def test_test_only_and_doc_only_changes_are_low():
    res_tests = cpr.classify_diff(
        [_ns("pc/test_vm.py"), _ns("pc/test_reviews.py")],
        [_num("pc/test_vm.py", 20, 5), _num("pc/test_reviews.py", 12, 6)],
    )
    assert res_tests["tier"] == "low"
    assert res_tests["auto_merge_eligible"] is True
    assert res_tests["labels_to_add"] == ["risk:low"]

    res_docs = cpr.classify_diff(
        [_ns("docs/guide.md"), _ns("playbook/03-modelling.md")],
        [_num("docs/guide.md", 30, 5), _num("playbook/03-modelling.md", 10, 2)],
    )
    assert res_docs["tier"] == "low"
    assert res_docs["auto_merge_eligible"] is True


def test_bounded_pc_fix_with_tests_is_low_or_medium():
    # Small fix (<= 120 lines, <= 4 files) with tests -> low
    small = cpr.classify_diff(
        [_ns("pc/vm.py"), _ns("pc/test_vm.py")],
        [_num("pc/vm.py", 15, 4), _num("pc/test_vm.py", 35, 0)],
        patch_text="+++ b/pc/vm.py\n@@ -630,4 +630,10 @@ def _prlctl(*args):\n+    max_attempts = 3\n",
    )
    assert small["tier"] == "low"
    assert small["auto_merge_eligible"] is True

    # Larger bounded fix (> 120 lines, <= 350 lines) with tests -> medium
    med = cpr.classify_diff(
        [_ns("pc/backends.py"), _ns("pc/job_runner.py"), _ns("pc/test_jobs_and_cli.py")],
        [_num("pc/backends.py", 80, 10), _num("pc/job_runner.py", 40, 10), _num("pc/test_jobs_and_cli.py", 90, 0)],
        max_tier="medium",
    )
    assert med["tier"] == "medium"
    assert med["auto_merge_eligible"] is True
    assert med["labels_to_add"] == ["risk:medium"]

    # Under max_tier="low", medium is NOT eligible
    med_strict = cpr.classify_diff(
        [_ns("pc/backends.py"), _ns("pc/test_jobs_and_cli.py")],
        [_num("pc/backends.py", 90, 10), _num("pc/test_jobs_and_cli.py", 90, 0)],
        max_tier="low",
    )
    assert med_strict["tier"] == "medium"
    assert med_strict["auto_merge_eligible"] is False
    assert "needs-human" in med_strict["labels_to_add"]


def test_high_risk_paths_and_self_modification_are_always_blocked():
    for path in (
        ".github/workflows/ci.yml",
        "scripts/classify_pr_risk.py",
        "scripts/check_attribution.py",
        "skills/cad-audit/SKILL.md",
        "CLAUDE.md",
        "pc/server.py",
        "pc/tunnel.py",
        "pc/reviews.py",
        "cad_daddy.toml",
        "solidworks/sw_instance.py",
    ):
        res = cpr.classify_diff(
            [_ns(path), _ns("pc/test_vm.py")],
            [_num(path, 5, 1), _num("pc/test_vm.py", 10, 0)],
            max_tier="medium",
        )
        assert res["tier"] == "high", f"expected {path} to be high risk"
        assert res["auto_merge_eligible"] is False
        assert "needs-human" in res["labels_to_add"]

    # Unit tests inside solidworks/ remain low risk
    sw_test = cpr.classify_diff(
        [_ns("solidworks/test_sw_instance.py")],
        [_num("solidworks/test_sw_instance.py", 20, 2)],
    )
    assert sw_test["tier"] == "low"
    assert sw_test["auto_merge_eligible"] is True


def test_sensitive_diff_hunks_untested_code_renames_and_size_escalate_to_high():
    # Editing allowed_script_roots inside pc/config.py escalates to high even with tests
    patch_sec = (
        "+++ b/pc/config.py\n"
        "@@ -213,5 +213,6 @@ def allowed_script_roots_from_config(cfg):\n"
        "+    if cwd.parent != cwd:\n"
    )
    sec = cpr.classify_diff(
        [_ns("pc/config.py"), _ns("pc/test_config.py")],
        [_num("pc/config.py", 3, 1), _num("pc/test_config.py", 10, 0)],
        patch_text=patch_sec,
    )
    assert sec["tier"] == "high"
    assert any("allowed_script_roots" in r for r in sec["reasons"])

    # Editing non-test code without any test file escalates to high
    untested = cpr.classify_diff(
        [_ns("pc/friction.py")],
        [_num("pc/friction.py", 5, 2)],
    )
    assert untested["tier"] == "high"
    assert any("without adding/updating unit tests" in r for r in untested["reasons"])

    # Deleting a test file escalates to high
    del_test = cpr.classify_diff(
        [_ns("pc/test_old.py", status="D")],
        [_num("pc/test_old.py", 0, 15)],
    )
    assert del_test["tier"] == "high"
    assert any("deletes test file" in r for r in del_test["reasons"])

    # Renaming a high-risk file cannot evade detection
    renamed = cpr.classify_diff(
        [_ns("pc/moved_server.py", status="R", old_path="pc/server.py"), _ns("pc/test_vm.py")],
        [_num("pc/moved_server.py", 1, 1), _num("pc/test_vm.py", 5, 0)],
    )
    assert renamed["tier"] == "high"

    # Oversized diff (> 350 lines) escalates to high
    big = cpr.classify_diff(
        [_ns("pc/friction.py"), _ns("pc/test_friction_audit.py")],
        [_num("pc/friction.py", 220, 50), _num("pc/test_friction_audit.py", 120, 0)],
    )
    assert big["tier"] == "high"
    assert any("exceeds medium limit" in r for r in big["reasons"])

    # Binary files escalate to high
    binary = cpr.classify_diff(
        [_ns("docs/pic.png")],
        [_num("docs/pic.png", 0, 0, binary=True)],
    )
    assert binary["tier"] == "high"
    assert any("binary" in r for r in binary["reasons"])


def test_classify_git_range_end_to_end(tmp_path: Path):
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True).stdout

    git("init")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.com")
    (tmp_path / "pc").mkdir()
    (tmp_path / "pc" / "helper.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "pc" / "test_helper.py").write_text("def test_add():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD").strip()

    (tmp_path / "pc" / "helper.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")
    (tmp_path / "pc" / "test_helper.py").write_text(
        "def test_add():\n    assert 1 + 1 == 2\n\ndef test_add_str():\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-m", "fix helper with test")
    head = git("rev-parse", "HEAD").strip()

    res = cpr.classify_git_range(tmp_path, f"{base}..{head}", max_tier="medium")
    assert res["tier"] == "low"
    assert res["auto_merge_eligible"] is True
    assert json.loads(json.dumps(res))["stats"]["files_changed"] == 2
