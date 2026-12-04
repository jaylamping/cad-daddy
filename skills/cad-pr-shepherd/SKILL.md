---
name: cad-pr-shepherd
description: Automated CI wait, independent cross-model code review, bounded fix loop, and severity-gated merge for cad-daddy PRs. Use after opening an audit PR or on demand for any open PR.
---

# cad-pr-shepherd — Severity-Gated PR Review, Fix & Merge

Shepherd a `cad-daddy` pull request through deterministic GitHub Actions CI, an independent cross-model code review, up to 2 fix cycles, and automated squash-merge **only when risk is at or below the configured ceiling** (`max_tier = medium` by default).

## Security & Safety Rules

- **Zero VM wakeups:** Never start `joey-vm` or invoke `prlctl` during PR review or CI checks.
- **No self-approval:** The agent that authored the PR (or read raw untrusted telemetry) MUST NOT approve or merge it without a fresh independent reviewer on a **different model/provider**.
- **Clean reviewer context:** Never pass raw untrusted telemetry logs or job output into the reviewer brief — pass only the PR URL/number, git diff range (`origin/main..HEAD`), CI check results, and risk-classifier output.
- **Trusted risk classifier:** Always evaluate `scripts/classify_pr_risk.py` from `origin/main` (via `git show origin/main:scripts/classify_pr_risk.py`), never from an unreviewed PR head.
- **No force-push, no AI attribution:** Never force-push. Always pass `scripts/check_attribution.py` on commits and PR body/comments.

## Risk Ceiling (`--max-tier medium`)

| Tier | Examples | Default Action |
|---|---|---|
| `low` | Test-only fixes, passive docs/playbooks, tiny (`<=120` lines, `<=4` files) non-security fixes with tests | **Auto-merge** after green CI + cross-model `APPROVE` |
| `medium` | Bounded (`<=350` lines, `<=8` files) non-security `pc/` fixes with unit tests | **Auto-merge** after green CI + cross-model `APPROVE` |
| `high` | `.github/*`, `scripts/check_attribution.py`, `scripts/classify_pr_risk.py`, `skills/*`, `CLAUDE.md`, `cad_daddy.toml`, `pc/server.py`, `pc/tunnel.py`, `pc/reviews.py`, non-test `solidworks/*.py`, security/lease/VM-control diff hunks, untested production code, binary files, deleted tests, oversized diffs | **Always human-only** (`needs-human` label; review + fix CI if needed, never auto-merge) |

## Protocol

1. **Fetch PR state & wait for CI checks:**
   - Check PR metadata (`gh pr view <num> --json number,url,state,isDraft,headRefName,headRefOid,baseRefName,mergeable,statusCheckRollup`).
   - Run the deterministic risk classifier from `origin/main` against `origin/main..<head_sha>`:
     ```bash
     git fetch origin main <branch>
     CLASSIFIER="$(mktemp)"
     git show origin/main:scripts/classify_pr_risk.py > "$CLASSIFIER"
     python3 "$CLASSIFIER" --repo /Users/joseph/code/cad-daddy --range "origin/main..<head_sha>" --max-tier medium --json
     ```
   - Wait for required GitHub Actions checks on `<head_sha>`:
     - `pytest (ubuntu-latest)`
     - `pytest (windows-latest)`
     - `no AI attribution`
     - `risk classification`

2. **Independent cross-model code review:**
   - Use T3 Code `orchestrator_capabilities` + `delegate_task` (`role: "review"`) targeting a **different provider/model** than the author (for example, Codex/OpenAI or Claude/Anthropic reviewing a Gemini PR, or Gemini/Codex reviewing a Claude PR).
   - Provide only:
     - PR number, branch, head SHA, and `git diff origin/main..<head_sha>`
     - CI check conclusions and deterministic risk JSON
   - Ask the reviewer to return:
     - `verdict`: `APPROVE` or `CHANGES_REQUESTED`
     - `risk_override`: `none` or `high` (set `high` if the diff introduces subtle security, concurrency, or live-COM risk the deterministic rules missed)
     - Numbered findings labeled `blocker`, `major`, or `minor` with file + line references.

3. **Bounded fix loop (max 2 rounds):**
   - If CI failed OR reviewer returned `CHANGES_REQUESTED` with any `blocker`/`major` finding:
     - Check out the PR branch in a clean isolated git worktree (never disturbing `/Users/joseph/code/cad-daddy` if it is on another branch or dirty).
     - Fix the CI failure / review findings cleanly, run `uv run --no-project --with pytest --with numpy --with scipy --with psutil pytest -q` and `python3 scripts/check_attribution.py range origin/main..HEAD`, commit, push (no force-push), and remove the temporary worktree.
     - Wait for CI on the new head SHA, re-run the trusted risk classifier, and launch a **new** `delegate_task` reviewer to verify the updated diff.
   - If still not clean after 2 fix rounds, stop and escalate to human review.

4. **Severity-gated merge decision:**
   - **Auto-merge ONLY if ALL 6 gates pass on the exact current `<head_sha>`:**
     1. Every GitHub Actions check on `<head_sha>` is `SUCCESS`.
     2. Trusted `classify_pr_risk.py --max-tier medium` returned `auto_merge_eligible == true` (`low` or `medium`).
     3. Independent cross-model reviewer returned `APPROVE` on `<head_sha>` with zero unresolved `blocker`/`major` findings and `risk_override != high`.
     4. `mergeable == MERGEABLE`.
     5. Attribution check passed on commit range and PR body.
     6. Post a concise PR comment summarizing CI results, risk tier, and review checks (no AI attribution markers), run `gh pr ready <num>` if draft, and merge with:
        ```bash
        gh pr merge <num> --squash --delete-branch
        ```
   - **Otherwise (high risk, reviewer escalation, or unresolved failure):**
     - Ensure label `needs-human` is applied, post a concise comment stating the CI status, risk tier/reasons, and reviewer summary, leave the PR unmerged for the maintainer, and stop.

5. **Safe local CD (post-merge):**
   - Only if `/Users/joseph/code/cad-daddy` is currently on branch `main` AND `git status --porcelain` is empty, fast-forward it with `git -C /Users/joseph/code/cad-daddy pull --ff-only origin main`. Otherwise leave the local checkout untouched and report that `origin/main` was updated.
