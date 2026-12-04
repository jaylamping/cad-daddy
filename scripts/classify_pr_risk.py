#!/usr/bin/env python3
"""Deterministic PR risk classifier for cad-daddy CI/CD and severity-gated auto-merge.

Pure stdlib, zero LLM calls, zero VM wakeups. Evaluates a git diff range objectively
into `low`, `medium`, or `high` based on touched paths, sensitive diff hunks, test
coverage, and diff size.

Usage:
  python3 scripts/classify_pr_risk.py --range origin/main..HEAD --max-tier medium --json
  python3 scripts/classify_pr_risk.py --range BASE..HEAD --markdown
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

# Paths that ALWAYS require human review (security boundaries, CI/policy self-modification,
# agent instructions, global defaults, and live SolidWorks COM/FEA code).
HIGH_RISK_EXACT = frozenset(
    {
        "CLAUDE.md",
        "AGENTS.md",
        "cad_daddy.toml",
        "scripts/check_attribution.py",
        "scripts/classify_pr_risk.py",
        "pc/server.py",
        "pc/tunnel.py",
        "pc/reviews.py",
    }
)

HIGH_RISK_GLOBS = (
    ".github/*",
    ".github/**",
    "skills/*",
    "skills/**",
    "solidworks/*",
    "solidworks/**",
)

# Passive documentation / example files that do not require code test changes.
DOC_ONLY_EXACT = frozenset(
    {
        "README.md",
        "cad_daddy.example.toml",
        "RULES.md",
        ".gitignore",
    }
)

DOC_ONLY_GLOBS = (
    "docs/*",
    "docs/**",
    "playbook/*",
    "playbook/**",
)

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


def is_test_file(path: str) -> bool:
    p = _norm_path(path)
    name = Path(p).name
    return name.startswith("test_") and name.endswith(".py")


def is_doc_only_file(path: str) -> bool:
    p = _norm_path(path)
    if p in HIGH_RISK_EXACT or any(fnmatch.fnmatch(p, g) for g in (".github/*", ".github/**", "skills/*", "skills/**")):
        return False
    if p in DOC_ONLY_EXACT:
        return True
    if any(fnmatch.fnmatch(p, g) for g in DOC_ONLY_GLOBS):
        return True
    return p.endswith(".md")


def is_high_risk_path(path: str) -> str | None:
    p = _norm_path(path)
    if is_test_file(p):
        return None
    if p in HIGH_RISK_EXACT:
        return f"touches high-risk path `{p}`"
    for pattern in HIGH_RISK_GLOBS:
        if fnmatch.fnmatch(p, pattern):
            return f"touches high-risk area `{p}` (matches `{pattern}`)"
    return None


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"git exit {res.returncode}").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {err}")
    return res.stdout


def parse_name_status(text: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        parts = raw.split("\t")
        status = parts[0].strip()
        code = status[0]
        if code in ("R", "C") and len(parts) >= 3:
            entries.append({"status": code, "old_path": _norm_path(parts[1]), "path": _norm_path(parts[2])})
        elif len(parts) >= 2:
            p = _norm_path(parts[1])
            entries.append({"status": code, "old_path": p, "path": p})
    return entries


def parse_numstat(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        parts = raw.split("\t")
        if len(parts) < 3:
            continue
        add_s, del_s = parts[0].strip(), parts[1].strip()
        binary = add_s == "-" or del_s == "-"
        additions = 0 if binary else int(add_s)
        deletions = 0 if binary else int(del_s)
        # Rename numstat can look like `pc/{a.py => b.py}` or `old => new`; track both when present.
        path_raw = parts[2].strip()
        rows.append(
            {
                "path": _norm_path(path_raw),
                "additions": additions,
                "deletions": deletions,
                "binary": binary,
            }
        )
    return rows


def scan_sensitive_patch(patch_text: str) -> list[str]:
    """Scan unified diff hunks for sensitive markers in non-test code files."""
    findings: list[str] = []
    seen: set[str] = set()
    current_file = ""
    for line in patch_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target.startswith("b/"):
                target = target[2:]
            current_file = "" if target == "/dev/null" else _norm_path(target)
            continue
        if not current_file or is_test_file(current_file) or is_doc_only_file(current_file):
            continue
        check_line = ""
        if line.startswith("@@ "):
            # Extract trailing hunk context header after the second `@@`
            parts = line.split("@@", 2)
            check_line = parts[2] if len(parts) == 3 else ""
        elif (line.startswith("+") and not line.startswith("+++")) or (
            line.startswith("-") and not line.startswith("---")
        ):
            check_line = line[1:]
        else:
            continue
        for pat, desc in SENSITIVE_DIFF_MARKERS:
            if pat.search(check_line):
                msg = f"`{current_file}` {desc}"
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

    all_paths: list[str] = []
    test_files: list[str] = []
    doc_files: list[str] = []
    non_test_code_files: list[str] = []
    deleted_test_files: list[str] = []

    for entry in name_status:
        status = entry["status"]
        p = _norm_path(entry["path"])
        old_p = _norm_path(entry.get("old_path") or p)
        all_paths.append(p)

        for candidate in dict.fromkeys([old_p, p]):
            hr = is_high_risk_path(candidate)
            if hr and hr not in high_reasons:
                high_reasons.append(hr)

        if is_test_file(p) or is_test_file(old_p):
            if status == "D":
                deleted_test_files.append(old_p)
            else:
                test_files.append(p)
        elif is_doc_only_file(p) and is_doc_only_file(old_p):
            doc_files.append(p)
        else:
            non_test_code_files.append(p)

    additions = sum(int(r["additions"]) for r in numstat)
    deletions = sum(int(r["deletions"]) for r in numstat)
    total_lines = additions + deletions
    files_changed = len(name_status)

    # Binary changes always require human review
    for r in numstat:
        if r.get("binary"):
            high_reasons.append(f"modifies binary file `{r['path']}`")

    if deleted_test_files:
        high_reasons.append(f"deletes test file(s): {', '.join(f'`{p}`' for p in deleted_test_files)}")

    test_add = sum(int(r["additions"]) for r in numstat if is_test_file(r["path"]))
    test_del = sum(int(r["deletions"]) for r in numstat if is_test_file(r["path"]))
    if test_del - test_add > MAX_NET_TEST_DELETIONS:
        high_reasons.append(f"net test deletion of {test_del - test_add} lines exceeds limit ({MAX_NET_TEST_DELETIONS})")

    if total_lines > MAX_MEDIUM_LINES:
        high_reasons.append(f"diff size {total_lines} lines exceeds medium limit ({MAX_MEDIUM_LINES})")
    if files_changed > MAX_MEDIUM_FILES:
        high_reasons.append(f"{files_changed} files changed exceeds medium limit ({MAX_MEDIUM_FILES})")

    if non_test_code_files and not test_files:
        high_reasons.append(
            "modifies non-test code without adding/updating unit tests: "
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
            low_reasons.append("changes only unit tests and passive documentation")
        elif test_files:
            low_reasons.append("changes only unit tests")
        elif doc_files:
            low_reasons.append("changes only passive documentation")
        else:
            low_reasons.append("empty diff")
        reasons = low_reasons
    elif total_lines <= MAX_LOW_CODE_LINES and files_changed <= MAX_LOW_CODE_FILES:
        tier = "low"
        low_reasons.append(
            f"small non-security fix ({total_lines} lines across {files_changed} files) with test coverage"
        )
        reasons = low_reasons
    else:
        tier = "medium"
        medium_reasons.append(
            f"bounded non-security code change ({total_lines} lines across {files_changed} files) with test coverage"
        )
        reasons = medium_reasons

    eligible = TIER_ORDER[tier] <= TIER_ORDER[max_tier]
    return {
        "schema_version": 1,
        "tier": tier,
        "max_tier": max_tier,
        "auto_merge_eligible": eligible,
        "labels_to_add": [f"risk:{tier}"] + ([] if eligible else ["needs-human"]),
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
    ns_out = _git(repo, "diff", "--name-status", "--find-renames", rev_range)
    num_out = _git(repo, "diff", "--numstat", rev_range)
    patch_out = _git(repo, "diff", "--unified=0", rev_range)
    res = classify_diff(
        parse_name_status(ns_out),
        parse_numstat(num_out),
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
        f"- **Test files touched:** {len(st['test_files'])}",
        f"- **Non-test code files:** {len(st['non_test_code_files'])}",
        "",
        "### Reasons",
    ]
    for r in result["reasons"]:
        lines.append(f"- {r}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic PR risk classifier for cad-daddy")
    parser.add_argument("--range", required=True, help="Git diff range, e.g. origin/main..HEAD")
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
