#!/usr/bin/env python3
"""Model-change scope guard (strategy-score-lifecycle step 4).

A threshold/gate/weight change must not be hidden inside a UI, reliability,
refactor, or cleanup commit. A commit that changes a decision parameter must:

1. be a dedicated model commit: its subject is scoped ``model:`` (or
   ``MODEL_AFFECTING``), e.g. ``model(entry): anti-chase 2.0 -> 1.5 ATR``;
2. update the model ledger ``docs/MODEL_CHANGELOG.md`` somewhere in the
   same pull request / range -- the ledger row cites the code commit, so
   it cannot be written in the same commit as the change it documents
   (PR #71's row was added in the merge commit, citing the code commit);
3. touch no unrelated files -- only the decision modules, the manifest,
   the ledger, model docs, decision-gate tests, and the governance tooling
   itself may share the commit.

Why a diff script in CI instead of CODEOWNERS: this repository has a
single maintainer with a waiver and no second human reviewer, so a
CODEOWNERS review requirement cannot be enforced by anyone; a
deterministic, machine-enforceable check that runs on every pull request
and every push to main is the mechanism that fits. The value check itself
(manifest == shipped code) is enforced by ``scripts/wfh_council.py
validate``; this guard enforces the *hiding* rule that the value check
cannot see.

A commit that touches a decision module without changing any parameter
line (a comment, a bug fix elsewhere in the file) is not a model-parameter
change and is not constrained. The parameter test is deliberately
line-based: a changed ``+``/``-`` diff line that names a decision
parameter (policy field, gate comparison, gates_pass, or manifest key).

Merge commits are skipped: they introduce no change of their own, they
only combine branch commits that are checked individually. This matters
because CI checks out the pull-request merge commit, whose diff against
its first parent is the whole branch -- without the skip, the merge
commit itself would false-positive on every model-parameter PR.

Usage:
    python scripts/verify_model_change_scope.py [--base <ref>] [--head <ref>]

Defaults: base HEAD~1, head HEAD. An empty --base (CI push events without
a ``before`` SHA) falls back to HEAD~1. Exit 0 when every model-parameter
commit in the range passes; exit 2 with one line per violation otherwise.

Calibration: run retroactively on PR #71's code commit 15d7bcf alone, the
guard flags two violations -- the subject is not scoped ``model:`` and no
ledger row is in that single-commit range (the row was added later, in the
merge commit eb0a6d67). Run on the whole PR range bac16f31..eb0a6d67 it
flags scope only, because the ledger row is present in the range and the
file set passes: README, microstructure.py, the decision-gate tests and
the model docs are related companions. The manifest was never updated at
all, which is what ``wfh_council.py validate`` now catches. The
allowed-companion set is calibrated from PR #71's actual file list: it
also admits ``test_strict_score_v2_gate.py`` (its late-state expectations
move with the anti-chase threshold) and
``frontend/components/decision-terminal.tsx`` (it renders the decision
packet, including the rejection reason). A new decision-surface file is
admitted by a ``model:`` commit that proves it belongs, not by widening
the set speculatively.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

MODEL_FILES = {
    "backend/src/waterfallhunter/core/entry_decision.py",
    "backend/src/waterfallhunter/config.py",
    ".agents/wfh-council/manifest.json",
}

LEDGER = "docs/MODEL_CHANGELOG.md"

# Files that may legitimately share a model-parameter commit: the ledger,
# model docs, the execution-gate module, the dashboard projection that
# surfaces gate outputs, decision-gate tests, and the governance tooling.
ALLOWED_COMPANIONS = {
    LEDGER,
    "README.md",
    "docs/MODEL.md",
    "docs/DECISION_ENGINE.md",
    "docs/CURRENT_STATUS.md",
    "backend/src/waterfallhunter/core/microstructure.py",
    "backend/src/waterfallhunter/core/dashboard_projection.py",
    "backend/tests/test_entry_decision.py",
    "backend/tests/test_microstructure.py",
    "backend/tests/test_dashboard_projection.py",
    "backend/tests/test_strict_score_v2_gate.py",
    "backend/tests/test_wfh_council.py",
    "backend/tests/test_wfh_council_crosscheck.py",
    "backend/tests/test_model_change_scope_guard.py",
    "backend/tests/test_production_deployment_contract.py",
    "frontend/components/decision-terminal.tsx",
    "scripts/wfh_council.py",
    "scripts/verify_model_change_scope.py",
    ".github/workflows/ci.yml",
}

# A changed diff line naming one of these is a decision-parameter change.
PARAMETER_PATTERNS = (
    "entry_ready_minimum",
    "forming_minimum",
    "anti_chase_hard_block_atr",
    "anti_chase_atr",
    "max_analysis_age_seconds",
    "max_reference_age_seconds",
    "maximum_spread_pct",
    "maximum_slippage_pct",
    "timing_minimum",
    "timing >=",
    "coverage_minimum",
    "coverage_pct >=",
    "cross_exchange_hard_block",
    "cross_ok",
    "gates_pass",
    "live_trading_enabled",
)

SCOPE_RE = re.compile(r"^(model|MODEL_AFFECTING)(\([^)]*\))?:", re.IGNORECASE)


def _git(repo_root: Path, *args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", *args], cwd=repo_root, text=True, stderr=subprocess.STDOUT
        ).strip()
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"git {' '.join(args)} failed: {exc.output.strip()}") from exc


def _commits(repo_root: Path, base: str, head: str) -> list[tuple[str, str]]:
    output = _git(repo_root, "log", "--no-merges", "--format=%H %s", f"{base}..{head}")
    commits: list[tuple[str, str]] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        sha, _, subject = line.partition(" ")
        commits.append((sha, subject))
    return commits


def _commit_files(repo_root: Path, sha: str) -> list[str]:
    output = _git(
        repo_root, "diff-tree", "--no-commit-id", "--name-only", "-r",
        "--first-parent", "-m", sha,
    )
    return [line for line in output.splitlines() if line.strip()]


def _commit_parameter_lines(repo_root: Path, sha: str) -> list[str]:
    output = _git(
        repo_root, "diff-tree", "-p", "--first-parent", "-m",
        "--unified=0", sha, "--", *sorted(MODEL_FILES),
    )
    changed: list[str] = []
    for line in output.splitlines():
        if not line or line[0] not in "+-":
            continue
        if line.startswith(("+++", "---")):
            continue
        if any(pattern in line for pattern in PARAMETER_PATTERNS):
            changed.append(line)
    return changed


def _is_scoped(subject: str) -> bool:
    return bool(SCOPE_RE.match(subject.strip())) or "MODEL_AFFECTING" in subject


def check_range(repo_root: Path, base: str, head: str) -> list[str]:
    violations: list[str] = []
    parameter_changed = False
    ledger_touched = False
    for sha, subject in _commits(repo_root, base, head):
        files = _commit_files(repo_root, sha)
        if LEDGER in files:
            ledger_touched = True
        model_touched = sorted(set(files) & MODEL_FILES)
        if not model_touched:
            continue
        parameter_lines = _commit_parameter_lines(repo_root, sha)
        if not parameter_lines:
            continue
        parameter_changed = True
        short = sha[:12]
        if not _is_scoped(subject):
            violations.append(
                f"commit {short} changes model parameters "
                f"({', '.join(model_touched)}) but its subject "
                f"'{subject}' is not scoped model: / MODEL_AFFECTING"
            )
        unrelated = sorted(set(files) - MODEL_FILES - ALLOWED_COMPANIONS)
        if unrelated:
            violations.append(
                f"commit {short} bundles model-parameter changes with "
                f"unrelated files: {', '.join(unrelated)}"
            )
    if parameter_changed and not ledger_touched:
        violations.append(
            f"model parameters changed in {base}..{head} but "
            f"{LEDGER} was not updated anywhere in the range"
        )
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD~1")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()
    base = args.base or "HEAD~1"
    try:
        violations = check_range(repo_root, base, args.head)
    except RuntimeError as exc:
        print(f"model-change scope guard: ERROR: {exc}")
        return 2
    if violations:
        for violation in violations:
            print(f"model-change scope guard: VIOLATION: {violation}")
        return 2
    print(f"model-change scope guard: OK ({base}..{args.head})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
