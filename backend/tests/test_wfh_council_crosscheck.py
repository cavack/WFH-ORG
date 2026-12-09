"""Manifest-vs-shipped-code cross-check for the Council validator.

Regression cover for the calibration-drift governance hole: the old
``_validate_invariants`` compared the manifest against a hard-coded
``EXPECTED_INVARIANTS`` dict (78.0/1.2) and never read the decision code,
so the code drifted 78 -> 70 -> 72 -> 78 -- and PR #71 moved anti-chase
1.2 -> 2.0, timing >=10 -> >=5 and the cross rule hard -> soft -- without
any check noticing. The validator now reads the shipped values from
``entry_decision.py`` / ``config.py`` by AST and fails whenever manifest
and code disagree.

The unit tests run against a minimal fixture tree (stub decision modules)
so a deliberate mismatch can be introduced without touching the real tree.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import wfh_council as council

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts" / "wfh_council.py"

ENTRY_DECISION_STUB = '''\
from dataclasses import dataclass


@dataclass(frozen=True)
class EntryDecisionPolicy:
    forming_minimum: float = 55.0
    entry_ready_minimum: float = 78.0
    max_analysis_age_seconds: float = 180.0
    max_reference_age_seconds: float = 60.0
    anti_chase_hard_block_atr: float = 2.0
    maximum_spread_pct: float = 0.30
    maximum_slippage_pct: float = 0.30


def _base_decision(*, direction_ok, timing_ok, structure_ok, execution_ok, coverage_pct):
    gates_pass = (
        direction_ok
        and timing_ok
        and structure_ok
        and execution_ok
        and coverage_pct >= 65.0
    )
    return gates_pass


def build_entry_decision(*, timing):
    return {"timing_ok": timing >= 5.0}
'''

CONFIG_STUB = '''\
class Settings:
    live_trading_enabled: bool = False
'''

# The December contract values: manifest and code must agree on all of these.
EXPECTED = {
    "entry_ready_minimum": 78.0,
    "forming_minimum": 55.0,
    "anti_chase_atr": 2.0,
    "timing_minimum": 5.0,
    "coverage_minimum": 65.0,
    "cross_exchange_hard_block": False,
    "max_analysis_age_seconds": 180.0,
    "max_reference_age_seconds": 60.0,
    "maximum_spread_pct": 0.3,
    "maximum_slippage_pct": 0.3,
    "live_trading_enabled": False,
}


def _manifest(**overrides: object) -> dict:
    invariants = {
        **EXPECTED,
        "live_order_placement": "FORBIDDEN",
        "missing_evidence_directional_imputation": "FORBIDDEN",
        "persistence_before_notification": True,
        "immutable_signal_provenance": True,
        "frontend_decision_logic_authority": "BACKEND_ONLY",
    }
    invariants.update(overrides)
    return {"contract_version": "wfh_agent_council_v2", "protected_invariants": invariants}


@pytest.fixture()
def fixture_root(tmp_path: Path) -> Path:
    decision = tmp_path / "backend" / "src" / "waterfallhunter" / "core"
    decision.mkdir(parents=True)
    (decision / "entry_decision.py").write_text(ENTRY_DECISION_STUB, encoding="utf-8")
    (tmp_path / "backend" / "src" / "waterfallhunter" / "config.py").write_text(
        CONFIG_STUB, encoding="utf-8"
    )
    return tmp_path


def test_crosscheck_passes_when_manifest_and_code_agree(fixture_root: Path) -> None:
    assert council._validate_invariants(_manifest(), fixture_root) == []


def test_crosscheck_fails_on_anti_chase_mismatch(fixture_root: Path) -> None:
    # The exact September/December drift: manifest still says 1.2, code ships 2.0.
    # The old validator compared the manifest against a hard-coded 1.2 and
    # would have passed this manifest; the cross-check must not.
    manifest = _manifest(anti_chase_atr=1.2)
    errors = council._validate_invariants(manifest, fixture_root)

    assert len(errors) == 1
    assert "anti_chase_atr" in errors[0]
    assert "manifest 1.2" in errors[0]
    assert "shipped code 2.0" in errors[0]
    assert "entry_decision.py:anti_chase_hard_block_atr" in errors[0]


def test_crosscheck_fails_on_timing_mismatch(fixture_root: Path) -> None:
    manifest = _manifest(timing_minimum=10.0)
    errors = council._validate_invariants(manifest, fixture_root)

    assert len(errors) == 1
    assert "timing_minimum" in errors[0]
    assert "manifest 10.0" in errors[0]
    assert "shipped code 5.0" in errors[0]


def test_crosscheck_fails_when_cross_becomes_hard_gate(fixture_root: Path) -> None:
    decision = fixture_root / "backend" / "src" / "waterfallhunter" / "core" / "entry_decision.py"
    stub = decision.read_text(encoding="utf-8").replace(
        "and execution_ok\n        and coverage_pct >= 65.0",
        "and execution_ok\n        and cross_ok\n        and coverage_pct >= 65.0",
    )
    decision.write_text(stub, encoding="utf-8")

    errors = council._validate_invariants(_manifest(), fixture_root)

    assert len(errors) == 1
    assert "cross_exchange_hard_block" in errors[0]
    assert "manifest False" in errors[0]
    assert "shipped code True" in errors[0]


def test_crosscheck_fails_closed_when_code_value_unreadable(fixture_root: Path) -> None:
    decision = fixture_root / "backend" / "src" / "waterfallhunter" / "core" / "entry_decision.py"
    stub = decision.read_text(encoding="utf-8").replace(
        "    anti_chase_hard_block_atr: float = 2.0\n", ""
    )
    decision.write_text(stub, encoding="utf-8")

    errors = council._validate_invariants(_manifest(), fixture_root)

    assert len(errors) == 1
    assert "anti_chase_atr" in errors[0]
    assert "could not read shipped code value" in errors[0]


def test_crosscheck_fails_when_manifest_key_missing(fixture_root: Path) -> None:
    manifest = _manifest()
    del manifest["protected_invariants"]["timing_minimum"]

    errors = council._validate_invariants(manifest, fixture_root)

    assert errors == ["protected invariant timing_minimum is missing from the manifest"]


def test_read_shipped_decision_values_on_real_tree() -> None:
    values = council.read_shipped_decision_values(REPO)

    assert {key: entry["value"] for key, entry in values.items()} == EXPECTED
    for entry in values.values():
        assert entry["source"].startswith("backend/src/waterfallhunter/")


def test_validate_cli_passes_on_real_tree() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPTS), "validate", "--json"],
        cwd=REPO,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert json.loads(result.stdout) == {"status": "VALID", "errors": []}


def test_snapshot_carries_shipped_values_agreeing_with_manifest() -> None:
    manifest = council.load_manifest(REPO / ".agents" / "wfh-council" / "manifest.json")
    snapshot = council.build_snapshot(REPO, manifest)

    assert snapshot["shipped_decision_values"] == EXPECTED
    for key, value in EXPECTED.items():
        assert snapshot["protected_invariants"][key] == value
