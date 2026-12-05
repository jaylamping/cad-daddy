---
name: cad-pr-shepherd
description: Automated CI wait, independent cross-model code review, bounded fix loop, and severity-gated merge for cad-daddy PRs. Use after opening an audit PR or on demand for any open PR.
---

# cad-pr-shepherd — Severity-Gated PR Review, Fix & Merge

Shepherd a `cad-daddy` pull request through deterministic GitHub Actions CI, an independent cross-model code review, up to 2 fix cycles, and automated squash-merge **only when risk is at or below the configured ceiling** (`max_tier = medium` by default).

## Security & Safety Rules

- **Zero VM wakeups:** Never start `joey-vm` or invoke `prlctl` during PR review or CI checks.
- **No self-approval:** The agent that authored the PR (or read raw untrusted telemetry) MUST NOT approve or merge it without a fresh independent reviewer on a **different model/provider**.
- **Clean reviewer context:** Never pass raw untrusted telemetry logs or job output into the reviewer brief — pass only the PR URL/number, immutable merge-base diff (`<merge_base>..<head_sha>`), CI check results, and risk-classifier output.
- **Trusted default-branch policy scripts only:** Always load `scripts/classify_pr_risk.py` and `scripts/check_attribution.py` exclusively from verified `origin/main` (`git show origin/main:scripts/...`) and execute them in isolated Python (`python3 -I`) from a temp directory with explicit `--repo /Users/joseph/code/cad-daddy`. Never execute policy scripts from an unreviewed PR head or non-default target branch; fail closed (`high`) if `origin/main` lacks the script or if the PR targets a non-`main` branch.
- **Untrusted/fork heads stay off host execution:** Only check out and run local `pytest` in the fix loop for trusted same-repo branches authored by the maintainer or local audit agent. Never execute untrusted/fork PR code locally — rely on hosted GitHub Actions CI.
- **Revalidate base, head, and hold labels before merge:** Immediately before merging, re-fetch `baseRefName`, `baseRefOid`, `headRefOid`, `mergeable`, and `labels`. Abort and restart verification if the target branch, base SHA, or head SHA changed, or if `review:needs-human` / `risk:needs-human` is set. Always pass `--match-head-commit <head_sha>` to `gh pr merge`.
- **No force-push, no AI attribution:** Never force-push. Always pass trusted `check_attribution.py` on commits and PR body/comments.

## Risk Ceiling (`--max-tier medium`)

| Tier | Examples | Default Action |
|---|---|---|
| `low` | Collected test-only fixes (`pc/test_*.py`, `pc/*_test.py`, `solidworks/test_*.py`, `solidworks/*_test.py`), passive docs (`docs/**`, `README.md`), tiny (`<=120` lines, `<=4` files) non-security fixes with collected tests | **Auto-merge** after green CI + cross-model `APPROVE` |
| `medium` | Bounded (`<=350` lines, `<=8` files) non-security `pc/` fixes with collected unit tests | **Auto-merge** after green CI + cross-model `APPROVE` |
| `high` | `.github/*`, `.claude/*`, `scripts/*`, `skill/*`, `skills/*`, `playbook/*`, `RULES.md`, `CLAUDE.md`, `pyproject.toml`, `pytest.ini`, `tox.ini`, `setup.cfg`, `**/conftest.py`, `cad_daddy.toml`, `pc/server.py`, `pc/tunnel.py`, `pc/reviews.py`, non-test `solidworks/*.py`, security/lease/VM-control diff hunks, untested production code, deleted/de-collected tests, binary files, oversized diffs | **Always human-only** (`risk:needs-human` / `review:needs-human`; never auto-merge) |

## Protocol

1. **Resolve immutable PR metadata, hold labels, and CI checks:**
   - Fetch exact PR metadata (including `labels`):
     ```bash
     gh pr view <num> --json number,url,state,isDraft,baseRefName,baseRefOid,headRefName,headRefOid,headRepository,mergeable,labels,statusCheckRollup
     ```
   - If `review:needs-human` is already present, do not auto-merge until a human explicitly clears it.
   - Fetch `origin/main` plus the PR's immutable base and head refs:
     ```bash
     git -C /Users/joseph/code/cad-daddy fetch origin main <base_sha> pull/<num>/head
     MERGE_BASE="$(git -C /Users/joseph/code/cad-daddy merge-base <base_sha> <head_sha>)"
     ```
   - Copy BOTH trusted `origin/main` policy scripts into an isolated temp directory and run the classifier with `python3 -I`:
     ```bash
     WORKDIR="$(mktemp -d)"
     git -C /Users/joseph/code/cad-daddy show origin/main:scripts/classify_pr_risk.py > "$WORKDIR/classify_pr_risk.py"
     git -C /Users/joseph/code/cad-daddy show origin/main:scripts/check_attribution.py > "$WORKDIR/check_attribution.py"
     (cd "$WORKDIR" && python3 -I "$WORKDIR/classify_pr_risk.py" --repo /Users/joseph/code/cad-daddy --range "${MERGE_BASE}..<head_sha>" --max-tier medium --json)
     ```
     *(Fail closed to `high` if `baseRefName != "main"` or `origin/main` lacks `scripts/classify_pr_risk.py`.)*
   - Wait for all required GitHub Actions checks on `<head_sha>`:
     - `pytest (ubuntu-latest)`
     - `pytest (windows-latest)`
     - `no AI attribution`
     - `risk classification`

2. **Independent cross-model code review:**
   - Use T3 Code `orchestrator_capabilities` + `delegate_task` (`role: "review"`) targeting a **different provider/model** than the author (for example, Codex/OpenAI or Claude/Anthropic reviewing a Gemini PR, or Gemini/Codex reviewing a Claude PR).
   - Provide only:
     - PR number, base/head SHAs, and merge-base diff range `${MERGE_BASE}..<head_sha>`
     - CI check conclusions and deterministic risk JSON
   - Ask the reviewer to verify:
     - Correctness, edge cases, security boundaries, and cross-platform behavior
     - **Test relevance:** that added/updated collected tests actually exercise the changed code paths
     - Return `verdict` (`APPROVE` or `CHANGES_REQUESTED`), `risk_override` (`none` or `high`), and numbered findings (`blocker` / `major` / `minor` with file + line refs).

3. **Bounded fix loop (max 2 rounds, trusted same-repo branches only):**
   - If CI failed OR reviewer returned `CHANGES_REQUESTED` with any `blocker`/`major` finding:
     - Check out the PR branch in a clean isolated git worktree `$FIX_WT` (never disturbing `/Users/joseph/code/cad-daddy` if it is on another branch or dirty).
     - Fix the CI failure / review findings cleanly, run `uv run --no-project --with pytest --with numpy --with scipy --with psutil pytest -q`, commit in `$FIX_WT`, capture `NEW_SHA="$(git -C "$FIX_WT" rev-parse HEAD)"`, then run `(cd "$WORKDIR" && python3 -I "$WORKDIR/check_attribution.py" --repo "$FIX_WT" range "${MERGE_BASE}..${NEW_SHA}")` **after committing and before pushing**—stop and fix the commit message/author if it exits non-zero; only then push (no force-push) and remove `$FIX_WT`.
     - Wait for CI on `${NEW_SHA}`, re-run the trusted risk classifier on the new merge-base diff, and launch a **new** `delegate_task` reviewer to verify `${NEW_SHA}`.
   - If still not clean after 2 fix rounds, stop and escalate to human review.

4. **Severity-gated merge decision:**
   - **Auto-merge ONLY if ALL 6 gates pass on the exact current `<head_sha>`:**
     1. Every GitHub Actions check on `<head_sha>` is `SUCCESS`.
     2. Trusted `origin/main` `classify_pr_risk.py --max-tier medium` returned `auto_merge_eligible == true` (`low` or `medium`).
     3. Independent cross-model reviewer returned `APPROVE` on `<head_sha>` with zero unresolved `blocker`/`major` findings and `risk_override != high`.
     4. `mergeable == MERGEABLE` and no `risk:needs-human` / `review:needs-human` hold label is active.
     5. Trusted `origin/main` `check_attribution.py --repo /Users/joseph/code/cad-daddy` passed on commit range and PR body.
     6. Post a concise PR comment summarizing CI results, risk tier, and review checks (no AI attribution markers), run `gh pr ready <num>` if draft, wait for any re-triggered checks on `<head_sha>` to settle, **then immediately revalidate** `gh pr view <num> --json baseRefName,baseRefOid,headRefOid,mergeable,labels,statusCheckRollup` to confirm `baseRefName == "main"`, `baseRefOid == <reviewed_base_sha>`, `headRefOid == <reviewed_head_sha>`, `mergeable == MERGEABLE`, all four named required checks (`pytest (ubuntu-latest)`, `pytest (windows-latest)`, `no AI attribution`, `risk classification`) are present and every check in `statusCheckRollup` is `SUCCESS`, and no `risk:needs-human`/`review:needs-human` label appeared (if any changed, is missing, or failed, abort and restart verification), and merge immediately with head pinning:
        ```bash
        gh pr merge <num> --squash --delete-branch --match-head-commit <head_sha>
        ```
   - **Otherwise (high risk, reviewer escalation, or unresolved failure):**
     - Apply label `review:needs-human` (for reviewer escalations) or leave `risk:needs-human` (for deterministic high risk), post a concise comment stating the CI status, risk tier/reasons, and reviewer summary, leave the PR unmerged for the maintainer, and stop.

5. **Safe local CD (post-merge):**
   - Only if `/Users/joseph/code/cad-daddy` is currently on branch `main` AND `git status --porcelain` is empty, fast-forward it with `git -C /Users/joseph/code/cad-daddy pull --ff-only origin main`. Otherwise leave the local checkout untouched and report that `origin/main` was updated.
