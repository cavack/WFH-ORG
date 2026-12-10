"""Tests for the model-change scope guard (strategy-score-lifecycle step 4).

The guard is exercised against a throwaway git repository so each case can
introduce a deliberate violation without touching the real tree. The PR #71
retroactive calibration (commit 15d7bcf flags scope + ledger, nothing
else) is documented in the guard's docstring and in the governance report;
it is not asserted here because the backend CI job checks out shallow and
that commit's parent is not available there.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="git binary required for throwaway-repo fixtures",
)

REPO = Path(__file__).resolve().parents[2]
GUARD = REPO / "scripts" / "verify_model_change_scope.py"

DECISION_STUB = '''\
class EntryDecisionPolicy:
    entry_ready_minimum: float = 78.0
    anti_chase_hard_block_atr: float = 2.0


def build_entry_decision(*, timing):
    return {"timing_ok": timing >= 5.0}
'''

CONFIG_STUB = """\
class Settings:
    live_trading_enabled: bool = False
"""

MANIFEST_STUB = """\
{
  "contract_version": "wfh_agent_council_v2",
  "protected_invariants": {
    "entry_ready_minimum": 78.0,
    "anti_chase_atr": 2.0
  }
}
"""

LEDGER_STUB = "# Model Change Ledger\n\n| Date (UTC) | Commit | PR | Component |\n| --- | --- | --- | --- |\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


@pytest.fixture()
def model_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "guard-test@example.invalid")
    _git(repo, "config", "user.name", "Scope Guard Test")
    decision = repo / "backend" / "src" / "waterfallhunter" / "core"
    decision.mkdir(parents=True)
    (decision / "entry_decision.py").write_text(DECISION_STUB, encoding="utf-8")
    (repo / "backend" / "src" / "waterfallhunter" / "config.py").write_text(
        CONFIG_STUB, encoding="utf-8"
    )
    manifest = repo / ".agents" / "wfh-council"
    manifest.mkdir(parents=True)
    (manifest / "manifest.json").write_text(MANIFEST_STUB, encoding="utf-8")
    ledger = repo / "docs"
    ledger.mkdir(parents=True)
    (ledger / "MODEL_CHANGELOG.md").write_text(LEDGER_STUB, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "chore: baseline")
    return repo


def _commit(repo: Path, subject: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject)
    return _git(repo, "rev-parse", "HEAD")


def _change_parameter(repo: Path) -> None:
    decision = (
        repo / "backend" / "src" / "waterfallhunter" / "core" / "entry_decision.py"
    )
    decision.write_text(
        decision.read_text(encoding="utf-8").replace(
            "anti_chase_hard_block_atr: float = 2.0",
            "anti_chase_hard_block_atr: float = 1.5",
        ),
        encoding="utf-8",
    )


def _touch_ledger(repo: Path) -> None:
    ledger = repo / "docs" / "MODEL_CHANGELOG.md"
    ledger.write_text(
        ledger.read_text(encoding="utf-8") + "| 2026-12-10 | test | - | Entry Decision |\n",
        encoding="utf-8",
    )


def _run_guard(repo: Path, base: str, head: str) -> tuple[int, str]:
    result = subprocess.run(
        [
            sys.executable,
            str(GUARD),
            "--repo-root",
            str(repo),
            "--base",
            base,
            "--head",
            head,
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    return result.returncode, result.stdout


def test_scoped_model_commit_with_ledger_passes(model_repo: Path) -> None:
    base = _git(model_repo, "rev-parse", "HEAD")
    _change_parameter(model_repo)
    _touch_ledger(model_repo)
    head = _commit(model_repo, "model(entry): anti-chase 2.0 -> 1.5 ATR")

    rc, out = _run_guard(model_repo, base, head)

    assert rc == 0
    assert "OK" in out


def test_unscoped_model_commit_fails(model_repo: Path) -> None:
    base = _git(model_repo, "rev-parse", "HEAD")
    _change_parameter(model_repo)
    _touch_ledger(model_repo)
    head = _commit(model_repo, "fix(entry): anti-chase 1.5 ATR")

    rc, out = _run_guard(model_repo, base, head)

    assert rc == 2
    assert "not scoped model:" in out
    assert "15d7bcf" not in out


def test_model_commit_without_ledger_fails(model_repo: Path) -> None:
    base = _git(model_repo, "rev-parse", "HEAD")
    _change_parameter(model_repo)
    head = _commit(model_repo, "model(entry): anti-chase 2.0 -> 1.5 ATR")

    rc, out = _run_guard(model_repo, base, head)

    assert rc == 2
    assert "was not updated anywhere in the range" in out


def test_ledger_in_later_commit_of_range_passes(model_repo: Path) -> None:
    # The ledger row cites the code commit, so it cannot be written in the
    # same commit as the change it documents; it must be present somewhere
    # in the same range (as PR #71's row was, in the merge commit).
    base = _git(model_repo, "rev-parse", "HEAD")
    _change_parameter(model_repo)
    _commit(model_repo, "model(entry): anti-chase 2.0 -> 1.5 ATR")
    _touch_ledger(model_repo)
    head = _commit(model_repo, "docs: record anti-chase 1.5 ATR in model ledger")

    rc, out = _run_guard(model_repo, base, head)

    assert rc == 0
    assert "OK" in out


def test_model_commit_with_unrelated_file_fails(model_repo: Path) -> None:
    base = _git(model_repo, "rev-parse", "HEAD")
    _change_parameter(model_repo)
    _touch_ledger(model_repo)
    frontend = model_repo / "frontend" / "components"
    frontend.mkdir(parents=True)
    (frontend / "App.tsx").write_text("export const App = () => null;\n", encoding="utf-8")
    head = _commit(model_repo, "model(entry): anti-chase 2.0 -> 1.5 ATR")

    rc, out = _run_guard(model_repo, base, head)

    assert rc == 2
    assert "unrelated files" in out
    assert "frontend/components/App.tsx" in out


def test_non_parameter_touch_passes(model_repo: Path) -> None:
    base = _git(model_repo, "rev-parse", "HEAD")
    decision = (
        model_repo / "backend" / "src" / "waterfallhunter" / "core" / "entry_decision.py"
    )
    decision.write_text(
        decision.read_text(encoding="utf-8") + "\n# comment-only touch\n",
        encoding="utf-8",
    )
    head = _commit(model_repo, "fix(entry): clarify a comment")

    rc, out = _run_guard(model_repo, base, head)

    assert rc == 0
    assert "OK" in out


def test_non_model_commit_passes(model_repo: Path) -> None:
    base = _git(model_repo, "rev-parse", "HEAD")
    frontend = model_repo / "frontend" / "components"
    frontend.mkdir(parents=True)
    (frontend / "App.tsx").write_text("export const App = () => null;\n", encoding="utf-8")
    head = _commit(model_repo, "feat(ui): add app shell")

    rc, out = _run_guard(model_repo, base, head)

    assert rc == 0
    assert "OK" in out


def test_manifest_parameter_change_is_checked(model_repo: Path) -> None:
    base = _git(model_repo, "rev-parse", "HEAD")
    manifest = model_repo / ".agents" / "wfh-council" / "manifest.json"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace('"anti_chase_atr": 2.0', '"anti_chase_atr": 1.5'),
        encoding="utf-8",
    )
    _touch_ledger(model_repo)
    head = _commit(model_repo, "fix: lower anti-chase in manifest")

    rc, out = _run_guard(model_repo, base, head)

    assert rc == 2
    assert "not scoped model:" in out


def test_pr_merge_commit_is_not_flagged(model_repo: Path) -> None:
    # CI checks out the pull-request merge commit, whose diff against its
    # first parent is the whole branch. The merge commit itself introduces
    # no change, so the guard must skip it; the branch commit underneath
    # is checked on its own. Regression: PR #73's first CI run flagged
    # the merge commit "Merge cf7309c... into eb0a6d67..." for the
    # manifest change it merely combined.
    base = _git(model_repo, "rev-parse", "HEAD")
    default_branch = _git(model_repo, "branch", "--show-current")
    _git(model_repo, "checkout", "-q", "-b", "feature")
    _change_parameter(model_repo)
    _touch_ledger(model_repo)
    _commit(model_repo, "model(entry): anti-chase 2.0 -> 1.5 ATR")
    _git(model_repo, "checkout", "-q", default_branch)
    _git(
        model_repo,
        "merge",
        "-q",
        "--no-ff",
        "-m",
        "Merge branch 'feature' into master",
        "feature",
    )
    head = _git(model_repo, "rev-parse", "HEAD")

    rc, out = _run_guard(model_repo, base, head)

    assert rc == 0
    assert "OK" in out
