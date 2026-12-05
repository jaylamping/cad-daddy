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


def _num(path: str, add: int = 10, delete: int = 2, binary: bool = False, old_path: str | None = None) -> dict[str, object]:
    return {"old_path": old_path or path, "path": path, "additions": add, "deletions": delete, "binary": binary}


def test_test_only_and_doc_only_changes_are_low():
    res_tests = cpr.classify_diff(
        [_ns("pc/test_vm.py"), _ns("pc/test_reviews.py")],
        [_num("pc/test_vm.py", 20, 5), _num("pc/test_reviews.py", 12, 6)],
    )
    assert res_tests["tier"] == "low"
    assert res_tests["auto_merge_eligible"] is True
    assert res_tests["labels_to_add"] == ["risk:low"]

    res_docs = cpr.classify_diff(
        [_ns("docs/guide.md"), _ns("README.md")],
        [_num("docs/guide.md", 30, 5), _num("README.md", 10, 2)],
    )
    assert res_docs["tier"] == "low"
    assert res_docs["auto_merge_eligible"] is True


def test_bounded_pc_fix_with_tests_is_low_or_medium():
    # Small fix (<= 120 lines, <= 4 files) with collected tests -> low
    small = cpr.classify_diff(
        [_ns("pc/vm.py"), _ns("pc/test_vm.py")],
        [_num("pc/vm.py", 15, 4), _num("pc/test_vm.py", 35, 0)],
        patch_text="+++ b/pc/vm.py\n@@ -630,4 +630,10 @@ def _prlctl(*args):\n+    max_attempts = 3\n",
    )
    assert small["tier"] == "low"
    assert small["auto_merge_eligible"] is True

    # Larger bounded fix (> 120 lines, <= 350 lines) with collected tests -> medium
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
    assert "risk:needs-human" in med_strict["labels_to_add"]


def test_high_risk_paths_and_self_modification_are_always_blocked():
    for path in (
        ".github/workflows/ci.yml",
        ".github/test_bypass.py",
        ".claude/settings.json",
        "scripts/classify_pr_risk.py",
        "scripts/check_attribution.py",
        "scripts/test_helper.py",
        "skill/SKILL.md",
        "skills/cad-audit/SKILL.md",
        "skills/test_bypass.py",
        "playbook/03-modelling.md",
        "RULES.md",
        "CLAUDE.md",
        "pyproject.toml",
        "pytest.toml",
        ".pytest.toml",
        "pytest.ini",
        "pc/conftest.py",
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
        assert "risk:needs-human" in res["labels_to_add"]

    # Collected unit tests inside solidworks/ (both test_*.py and *_test.py) remain low risk
    sw_test = cpr.classify_diff(
        [_ns("solidworks/test_sw_instance.py"), _ns("pc/extra_test.py")],
        [_num("solidworks/test_sw_instance.py", 20, 2), _num("pc/extra_test.py", 10, 0)],
    )
    assert sw_test["tier"] == "low"
    assert sw_test["auto_merge_eligible"] is True


def test_sensitive_diff_hunks_untested_code_renames_and_collection_rules():
    # Editing allowed_script_roots inside pc/config.py escalates to high even with tests
    patch_sec = (
        "diff --git a/pc/config.py b/pc/config.py\n"
        "--- a/pc/config.py\n"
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

    # Whole-file deletion containing a sensitive marker is still caught (+++ /dev/null)
    patch_del = (
        "diff --git a/pc/guard.py b/pc/guard.py\n"
        "--- a/pc/guard.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-def check(p):\n"
        "-    return validate_script_path(p)\n"
    )
    del_sec = cpr.classify_diff(
        [_ns("pc/guard.py", status="D"), _ns("pc/test_vm.py")],
        [_num("pc/guard.py", 0, 2), _num("pc/test_vm.py", 2, 0)],
        patch_text=patch_del,
    )
    assert del_sec["tier"] == "high"
    assert any("validate_script_path" in r for r in del_sec["reasons"])

    # Rename from production code to test/docs that deletes sensitive lines MUST still be caught
    patch_rename_del = (
        "diff --git a/pc/guard.py b/pc/test_guard.py\n"
        "similarity index 50%\n"
        "rename from pc/guard.py\n"
        "rename to pc/test_guard.py\n"
        "--- a/pc/guard.py\n"
        "+++ b/pc/test_guard.py\n"
        "@@ -1,2 +1,1 @@\n"
        "-def check(p):\n"
        "-    return validate_script_path(p)\n"
        "+def test_dummy(): pass\n"
    )
    ren_sec = cpr.classify_diff(
        [_ns("pc/test_guard.py", status="R", old_path="pc/guard.py")],
        [_num("pc/test_guard.py", 1, 2, old_path="pc/guard.py")],
        patch_text=patch_rename_del,
    )
    assert ren_sec["tier"] == "high"
    assert any("validate_script_path" in r for r in ren_sec["reasons"])

    # Content-preserving rename from production code to test/doc (empty patch!) MUST still be high risk
    pure_ren = cpr.classify_diff(
        [_ns("pc/test_moved.py", status="R", old_path="pc/vm.py")],
        [_num("pc/test_moved.py", 0, 0, old_path="pc/vm.py")],
        patch_text="",
    )
    assert pure_ren["tier"] == "high"
    assert any("renames production code" in r for r in pure_ren["reasons"])

    # Deleting a collected test under an underscore subdir (e.g. pc/_helpers/test_h.py) MUST be caught
    del_sub = cpr.classify_diff(
        [_ns("pc/_helpers/test_h.py", status="D"), _ns("pc/test_vm.py")],
        [_num("pc/_helpers/test_h.py", 0, 5), _num("pc/test_vm.py", 5, 0)],
    )
    assert del_sub["tier"] == "high"
    assert any("deletes or de-collects test file" in r for r in del_sub["reasons"])

    # Editing non-test code with only uncollected or norecursedirs test files escalates to high
    fake_test = cpr.classify_diff(
        [
            _ns("pc/friction.py"),
            _ns("misc/test_fake.py"),
            _ns("pc/.hidden/test_ignored.py"),
            _ns("pc/CVS/test_cvs.py"),
            _ns("pc/foo.egg/test_egg.py"),
        ],
        [
            _num("pc/friction.py", 5, 2),
            _num("misc/test_fake.py", 10, 0),
            _num("pc/.hidden/test_ignored.py", 10, 0),
            _num("pc/CVS/test_cvs.py", 10, 0),
            _num("pc/foo.egg/test_egg.py", 10, 0),
        ],
    )
    assert fake_test["tier"] == "high"
    assert any("without adding/updating collected unit tests" in r for r in fake_test["reasons"])

    # Renaming a collected test out of pytest collection escalates to high
    decollect = cpr.classify_diff(
        [_ns("pc/helper_renamed.py", status="R", old_path="pc/test_old.py")],
        [_num("pc/helper_renamed.py", 1, 1, old_path="pc/test_old.py")],
    )
    assert decollect["tier"] == "high"
    assert any("de-collects test file" in r for r in decollect["reasons"])

    # Renaming a high-risk file cannot evade detection
    renamed = cpr.classify_diff(
        [_ns("pc/moved_server.py", status="R", old_path="pc/server.py"), _ns("pc/test_vm.py")],
        [_num("pc/moved_server.py", 1, 1, old_path="pc/server.py"), _num("pc/test_vm.py", 5, 0)],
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


def test_classify_git_range_end_to_end_including_quoted_paths_and_deletions(tmp_path: Path):
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).stdout

    git("init")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.com")
    (tmp_path / "pc").mkdir()
    (tmp_path / "pc" / "helper.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "pc" / "test_helper.py").write_text(
        "import helper\n\ndef test_add():\n    assert helper.add(1, 1) == 2\n",
        encoding="utf-8",
    )
    (tmp_path / "pc" / "guard.py").write_text(
        "def check(p):\n    return validate_script_path(p)\n",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD").strip()

    # 1. Small fix + collected test calling the changed helper -> low & eligible
    (tmp_path / "pc" / "helper.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")
    (tmp_path / "pc" / "test_helper.py").write_text(
        "import helper\n\ndef test_add():\n    assert helper.add(1, 1) == 2\n\n"
        "def test_add_str():\n    assert helper.add('2', '3') == 5\n",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-m", "fix helper with test")
    head_ok = git("rev-parse", "HEAD").strip()

    res_ok = cpr.classify_git_range(tmp_path, f"{base}..{head_ok}", max_tier="medium")
    assert res_ok["tier"] == "low"
    assert res_ok["auto_merge_eligible"] is True
    assert json.loads(json.dumps(res_ok))["stats"]["files_changed"] == 2

    # 2. Quoted/non-ASCII path under high-risk area + whole-file sensitive deletion -> high
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "café workflow.yml").write_text("name: x\n", encoding="utf-8")
    (tmp_path / "pc" / "guard.py").unlink()
    git("add", "-A")
    git("commit", "-m", "touch quoted high-risk path and delete guard")
    head_hi = git("rev-parse", "HEAD").strip()

    res_hi = cpr.classify_git_range(tmp_path, f"{head_ok}..{head_hi}", max_tier="medium")
    assert res_hi["tier"] == "high"
    assert any(".github/café workflow.yml" in r for r in res_hi["reasons"])
    assert any("validate_script_path" in r for r in res_hi["reasons"])

    # 3. check_attribution.py works when copied to a temp dir and invoked with --repo
    copy_script = tmp_path / "copied_check_attribution.py"
    copy_script.write_text((ROOT / "scripts" / "check_attribution.py").read_text(encoding="utf-8"), encoding="utf-8")
    chk = subprocess.run(
        [sys.executable, "-I", str(copy_script), "--repo", str(tmp_path), "range", f"{base}..{head_hi}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert chk.returncode == 0, chk.stderr
