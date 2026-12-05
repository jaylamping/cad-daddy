#!/usr/bin/env python3
"""Deterministic PR risk classifier for cad-daddy CI/CD and severity-gated auto-merge.

Pure stdlib, zero LLM calls, zero VM wakeups. Evaluates a git diff range objectively
into `low`, `medium`, or `high` based on touched paths, sensitive diff hunks, collected
test coverage, and diff size.

Usage:
  python3 -I scripts/classify_pr_risk.py --range "$(git merge-base origin/main HEAD)..HEAD" --max-tier medium --json
  python3 -I scripts/classify_pr_risk.py --range BASE...HEAD --markdown
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

TIER_ORDER = {"none": -1, "low": 0, "medium": 1, "high": 2}

# Configured pytest testpaths from pyproject.toml (`testpaths = ["pc", "solidworks"]`).
COLLECTED_TEST_ROOTS = ("pc/", "solidworks/")

# Paths that ALWAYS require human review (security boundaries, CI/policy/tooling,
# agent instructions, playbooks/rules, build/config files, and live SolidWorks COM/FEA code).
# Evaluated BEFORE test-file exemptions (except collected solidworks/test_*.py).
HIGH_RISK_EXACT = frozenset(
    {
        "CLAUDE.md",
        "AGENTS.md",
        "RULES.md",
        "pyproject.toml",
        "pytest.toml",
        ".pytest.toml",
        "pytest.ini",
        ".pytest.ini",
        "tox.ini",
        "setup.cfg",
        "cad_daddy.toml",
        "pc/server.py",
        "pc/tunnel.py",
        "pc/reviews.py",
    }
)

HIGH_RISK_BASENAMES = frozenset(
    {"conftest.py", "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg"}
)

# Matches pytest default norecursedirs plus repo-local scratch/cache dirs.
IGNORED_TEST_DIR_SEGMENTS = frozenset(
    {"__pycache__", "build", "CVS", "dist", "node_modules", "venv", ".venv", "{arch}", "_darcs", "_wip"}
)

HIGH_RISK_PREFIXES = (
    ".github/",
    ".claude/",
    "scripts/",
    "skill/",
    "skills/",
    "playbook/",
)

# Passive documentation / example files that do not require code test changes.
DOC_ONLY_EXACT = frozenset(
    {
        "README.md",
        "cad_daddy.example.toml",
        ".gitignore",
    }
)

DOC_ONLY_PREFIXES = ("docs/",)

# Security, auth, trust-boundary, or destructive VM-control identifiers.
# Checked in hunk headers (@@ ... @@ func) and changed lines of non-test code files.
SENSITIVE_DIFF_MARKERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\ballowed_script_roots", re.I), "touches allowed_script_roots trust boundary"),
    (re.compile(r"\bvalidate_script_path\b"), "touches validate_script_path trust boundary"),
    (re.compile(r"\b_verify_lease_token\b"), "touches VM lease token verification"),
    (re.compile(r"\b_lease_mutex\b"), "touches VM lease mutex locking"),
    (re.compile(r"\b_(?:set|clear)_drain\b"), "touches VM drain barrier logic"),
    (re.compile(r"\b(?:acquire|release)_lease\b"), "touches VM lease lifecycle control"),
    (re.compile(r"\bcmd_(?:start|stop)\b"), "touches VM start/stop lifecycle control"),
    (re.compile(r"\bapi_token|\bhmac\.compare_digest\b", re.I), "touches HTTP API authentication"),
    (re.compile(r"\bO_NOFOLLOW\b"), "touches symlink/path-traversal defense"),
    (re.compile(r"\b(?:eval|exec)\s*\("), "uses dynamic eval/exec"),
)

MAX_MEDIUM_LINES = 350
MAX_MEDIUM_FILES = 8
MAX_LOW_CODE_LINES = 120
MAX_LOW_CODE_FILES = 4
MAX_NET_TEST_DELETIONS = 20


def _norm_path(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def is_collected_test_file(path: str) -> bool:
    """True only for pytest-collected test files under pyproject.toml testpaths (pc/, solidworks/)."""
    p = _norm_path(path)
    if not any(p.startswith(prefix) for prefix in COLLECTED_TEST_ROOTS):
        return False
    parts = p.split("/")
    # Exclude hidden/underscore/egg/norecursedirs subdirectories that pytest skips by default
    for seg in parts[1:-1]:
        if seg.startswith((".", "_")) or seg.endswith(".egg") or seg in IGNORED_TEST_DIR_SEGMENTS:
            return False
    name = parts[-1]
    return (name.startswith("test_") or name.endswith("_test.py")) and name.endswith(".py")


def is_high_risk_path(path: str) -> str | None:
    p = _norm_path(path)
    if p in HIGH_RISK_EXACT:
        return f"touches high-risk path `{p}`"
    if Path(p).name in HIGH_RISK_BASENAMES:
        return f"touches pytest/build configuration `{p}`"
    for prefix in HIGH_RISK_PREFIXES:
        if p.startswith(prefix):
            return f"touches high-risk area `{p}` (under `{prefix}`)"
    if p.startswith("solidworks/") and not is_collected_test_file(p):
        return f"touches live SolidWorks/COM code `{p}`"
    return None


def is_doc_only_file(path: str) -> bool:
    p = _norm_path(path)
    if is_high_risk_path(p):
        return False
    if p in DOC_ONLY_EXACT:
        return True
    if any(p.startswith(prefix) for prefix in DOC_ONLY_PREFIXES):
        return True
    # Only root-level passive markdown (not CLAUDE.md/AGENTS.md/RULES.md, which are high-risk above)
    return "/" not in p and fnmatch.fnmatch(p, "*.md")


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"git exit {res.returncode}").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {err}")
    return res.stdout


def parse_name_status_z(text: str) -> list[dict[str, str]]:
    """Parse `git diff -z --name-status --find-renames` NUL-delimited output."""
    tokens = text.split("\0")
    entries: list[dict[str, str]] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        i += 1
        if not status:
            continue
        code = status[0]
        if code in ("R", "C"):
            if i + 1 >= len(tokens):
                break
            old_p = _norm_path(tokens[i])
            new_p = _norm_path(tokens[i + 1])
            i += 2
            entries.append({"status": code, "old_path": old_p, "path": new_p})
        else:
            if i >= len(tokens):
                break
            p = _norm_path(tokens[i])
            i += 1
            entries.append({"status": code, "old_path": p, "path": p})
    return entries


def parse_numstat_z(text: str) -> list[dict[str, Any]]:
    """Parse `git diff -z --numstat` NUL-delimited output."""
    tokens = text.split("\0")
    rows: list[dict[str, Any]] = []
    i = 0
    while i < len(tokens):
        rec = tokens[i]
        i += 1
        if not rec:
            continue
        parts = rec.split("\t", 2)
        if len(parts) < 3:
            continue
        add_s, del_s, path_field = parts[0], parts[1], parts[2]
        binary = add_s == "-" or del_s == "-"
        additions = 0 if binary else int(add_s)
        deletions = 0 if binary else int(del_s)
        if path_field == "":
            # Rename/copy in `-z --numstat`: empty path field followed by old\0new\0
            if i + 1 >= len(tokens):
                break
            old_p = _norm_path(tokens[i])
            new_p = _norm_path(tokens[i + 1])
            i += 2
            rows.append(
                {
                    "old_path": old_p,
                    "path": new_p,
                    "additions": additions,
                    "deletions": deletions,
                    "binary": binary,
                }
            )
        else:
            p = _norm_path(path_field)
            rows.append(
                {
                    "old_path": p,
                    "path": p,
                    "additions": additions,
                    "deletions": deletions,
                    "binary": binary,
                }
            )
    return rows


def _is_scannable_code(path: str) -> bool:
    return bool(path) and not is_collected_test_file(path) and not is_doc_only_file(path)


def scan_sensitive_patch(patch_text: str) -> list[str]:
    """Scan unified diff hunks for sensitive markers in non-test code files.

    Evaluates removed lines against the old path (`--- a/...`) and added lines against
    the new path (`+++ b/...`) so whole-file deletions and renames into test/doc paths
    never hide removed security/control logic.
    """
    findings: list[str] = []
    seen: set[str] = set()
    old_file = ""
    new_file = ""
    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            old_file = ""
            new_file = ""
            continue
        if line.startswith("--- "):
            src = line[4:].strip()
            if src.startswith("a/"):
                src = src[2:]
            old_file = "" if src == "/dev/null" else _norm_path(src)
            continue
        if line.startswith("+++ "):
            dst = line[4:].strip()
            if dst.startswith("b/"):
                dst = dst[2:]
            new_file = "" if dst == "/dev/null" else _norm_path(dst)
            continue

        targets: list[str] = []
        check_line = ""
        if line.startswith("@@ "):
            parts = line.split("@@", 2)
            check_line = parts[2] if len(parts) == 3 else ""
            targets = [p for p in dict.fromkeys([old_file, new_file]) if _is_scannable_code(p)]
        elif line.startswith("-") and not line.startswith("---"):
            check_line = line[1:]
            if _is_scannable_code(old_file):
                targets = [old_file]
        elif line.startswith("+") and not line.startswith("+++"):
            check_line = line[1:]
            if _is_scannable_code(new_file):
                targets = [new_file]
        else:
            continue

        for target in targets:
            for pat, desc in SENSITIVE_DIFF_MARKERS:
                if pat.search(check_line):
                    msg = f"`{target}` {desc}"
                    if msg not in seen:
                        seen.add(msg)
                        findings.append(msg)
    return findings


def classify_diff(
    name_status: list[dict[str, str]],
    numstat: list[dict[str, Any]],
    patch_text: str = "",
    *,
    max_tier: str = "medium",
) -> dict[str, Any]:
    if max_tier not in TIER_ORDER:
        raise ValueError(f"Unknown max_tier {max_tier!r}; choose from: {', '.join(TIER_ORDER)}")

    high_reasons: list[str] = []
    medium_reasons: list[str] = []
    low_reasons: list[str] = []

    test_files: list[str] = []
    doc_files: list[str] = []
    non_test_code_files: list[str] = []
    deleted_test_files: list[str] = []

    for entry in name_status:
        status = entry["status"]
        p = _norm_path(entry["path"])
        old_p = _norm_path(entry.get("old_path") or p)

        # Always apply high-risk path policy FIRST (including both sides of renames)
        for candidate in dict.fromkeys([old_p, p]):
            hr = is_high_risk_path(candidate)
            if hr and hr not in high_reasons:
                high_reasons.append(hr)

        old_is_test = is_collected_test_file(old_p)
        new_is_test = is_collected_test_file(p)
        if status == "R" and _is_scannable_code(old_p) and (new_is_test or is_doc_only_file(p)):
            high_reasons.append(f"renames production code `{old_p}` into test/doc path `{p}`")
        if status == "D" and old_is_test:
            deleted_test_files.append(old_p)
        elif old_is_test and not new_is_test:
            # Moving a test out of pytest collection removes coverage
            deleted_test_files.append(f"{old_p} -> {p}")
            if not is_doc_only_file(p):
                non_test_code_files.append(p)
        elif new_is_test:
            test_files.append(p)
        elif is_doc_only_file(p) and is_doc_only_file(old_p):
            doc_files.append(p)
        else:
            non_test_code_files.append(p)

    additions = sum(int(r["additions"]) for r in numstat)
    deletions = sum(int(r["deletions"]) for r in numstat)
    total_lines = additions + deletions
    files_changed = len(name_status)

    for r in numstat:
        if r.get("binary"):
            high_reasons.append(f"modifies binary file `{r['path']}`")

    if deleted_test_files:
        high_reasons.append(
            f"deletes or de-collects test file(s): {', '.join(f'`{p}`' for p in deleted_test_files)}"
        )

    test_add = sum(int(r["additions"]) for r in numstat if is_collected_test_file(r["path"]))
    test_del = sum(
        int(r["deletions"])
        for r in numstat
        if is_collected_test_file(r["path"]) or is_collected_test_file(str(r.get("old_path") or ""))
    )
    if test_del - test_add > MAX_NET_TEST_DELETIONS:
        high_reasons.append(f"net test deletion of {test_del - test_add} lines exceeds limit ({MAX_NET_TEST_DELETIONS})")

    if total_lines > MAX_MEDIUM_LINES:
        high_reasons.append(f"diff size {total_lines} lines exceeds medium limit ({MAX_MEDIUM_LINES})")
    if files_changed > MAX_MEDIUM_FILES:
        high_reasons.append(f"{files_changed} files changed exceeds medium limit ({MAX_MEDIUM_FILES})")

    if non_test_code_files and not test_files:
        high_reasons.append(
            "modifies non-test code without adding/updating collected unit tests: "
            + ", ".join(f"`{p}`" for p in non_test_code_files[:5])
        )

    for finding in scan_sensitive_patch(patch_text):
        if finding not in high_reasons:
            high_reasons.append(finding)

    if high_reasons:
        tier = "high"
        reasons = high_reasons
    elif not non_test_code_files:
        tier = "low"
        if test_files and doc_files:
            low_reasons.append("changes only collected unit tests and passive documentation")
        elif test_files:
            low_reasons.append("changes only collected unit tests")
        elif doc_files:
            low_reasons.append("changes only passive documentation")
        else:
            low_reasons.append("empty diff")
        reasons = low_reasons
    elif total_lines <= MAX_LOW_CODE_LINES and files_changed <= MAX_LOW_CODE_FILES:
        tier = "low"
        low_reasons.append(
            f"small non-security fix ({total_lines} lines across {files_changed} files) with collected test coverage"
        )
        reasons = low_reasons
    else:
        tier = "medium"
        medium_reasons.append(
            f"bounded non-security code change ({total_lines} lines across {files_changed} files) with collected test coverage"
        )
        reasons = medium_reasons

    eligible = TIER_ORDER[tier] <= TIER_ORDER[max_tier]
    return {
        "schema_version": 1,
        "tier": tier,
        "max_tier": max_tier,
        "auto_merge_eligible": eligible,
        "labels_to_add": [f"risk:{tier}"] + ([] if eligible else ["risk:needs-human"]),
        "reasons": reasons,
        "stats": {
            "files_changed": files_changed,
            "additions": additions,
            "deletions": deletions,
            "total_lines": total_lines,
            "test_files": sorted(set(test_files)),
            "doc_files": sorted(set(doc_files)),
            "non_test_code_files": sorted(set(non_test_code_files)),
        },
    }


def classify_git_range(repo: Path, rev_range: str, *, max_tier: str = "medium") -> dict[str, Any]:
    ns_out = _git(repo, "diff", "-z", "--name-status", "--find-renames", rev_range)
    num_out = _git(repo, "diff", "-z", "--numstat", rev_range)
    patch_out = _git(repo, "diff", "--unified=0", rev_range)
    res = classify_diff(
        parse_name_status_z(ns_out),
        parse_numstat_z(num_out),
        patch_out,
        max_tier=max_tier,
    )
    res["range"] = rev_range
    return res


def format_markdown(result: dict[str, Any]) -> str:
    tier = result["tier"].upper()
    verdict = "ELIGIBLE (pending CI + independent cross-model review)" if result["auto_merge_eligible"] else "HUMAN REVIEW REQUIRED"
    st = result["stats"]
    lines = [
        f"## PR Risk Classification: `{tier}`",
        "",
        f"- **Auto-merge policy (`max_tier={result['max_tier']}`):** {verdict}",
        f"- **Diff size:** {st['files_changed']} file(s), +{st['additions']} / -{st['deletions']} ({st['total_lines']} lines)",
        f"- **Collected test files touched:** {len(st['test_files'])}",
        f"- **Non-test code files:** {len(st['non_test_code_files'])}",
        "",
        "### Reasons",
    ]
    for r in result["reasons"]:
        lines.append(f"- {r}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic PR risk classifier for cad-daddy")
    parser.add_argument("--range", required=True, help="Git diff range, e.g. BASE...HEAD or MERGE_BASE..HEAD")
    parser.add_argument("--repo", default=str(ROOT), help="Path to git repository")
    parser.add_argument(
        "--max-tier",
        choices=("none", "low", "medium", "high"),
        default="medium",
        help="Highest risk tier eligible for automated merge (default: medium)",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    parser.add_argument("--markdown", action="store_true", help="Print Markdown summary")
    parser.add_argument(
        "--fail-if-ineligible",
        action="store_true",
        help="Exit non-zero when auto_merge_eligible is false",
    )
    args = parser.parse_args(argv)
    result = classify_git_range(Path(args.repo), args.range, max_tier=args.max_tier)
    if args.json:
        print(json.dumps(result, indent=2))
    elif args.markdown:
        print(format_markdown(result), end="")
    else:
        print(
            f"tier={result['tier']} auto_merge_eligible={result['auto_merge_eligible']} "
            f"(max_tier={result['max_tier']}, files={result['stats']['files_changed']}, "
            f"lines={result['stats']['total_lines']})"
        )
        for r in result["reasons"]:
            print(f"  - {r}")
    if args.fail_if_ineligible and not result["auto_merge_eligible"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
