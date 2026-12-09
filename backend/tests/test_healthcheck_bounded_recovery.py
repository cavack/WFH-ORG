"""Bounded healthcheck recovery (2026-12-09 incident).

On 2026-12-09 the systemd healthcheck recovery ran a full-stack
``docker compose up -d --remove-orphans`` after the backend stayed
degraded. The command reconciled the whole stack against a changed
compose file while a manually-created ollama container held the
application network: it failed midway after healthy containers had
already been stopped and disconnected, and the retry logic re-ran it
every minute because failed attempts consumed no budget and set no
cooldown. These tests prove the recovery can never do that again:
it only ever recreates the single unhealthy backend service, its
attempts are bounded, and a persistently unhealthy backend ends in
a reported failure state with the stack left as-is.
"""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ALL_SERVICES = (
    "waterfall-backend", "frontend", "watchdog",
    "prometheus", "grafana", "alertmanager",
)
SINGLE_SERVICE_COMMAND = [
    "up", "-d", "--no-deps", "--no-build", "--force-recreate",
    "waterfall-backend",
]


def _load_cutover_module(name: str):
    script = ROOT / "scripts/verify_production_cutover.py"
    spec = importlib.util.spec_from_file_location(name, script)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _snapshot(backend_status: str, others: str = "healthy") -> dict:
    services = {name: others for name in ALL_SERVICES}
    services["waterfall-backend"] = backend_status
    healthy = all(status == "healthy" for status in services.values())
    return {"healthy": healthy, "services": services}


def _seed_state(module, tmp_path, **overrides):
    module.CANONICAL_RUNTIME_DIR = tmp_path
    module.CANONICAL_STATE_FILE = tmp_path / "healthcheck-state.json"
    module.CANONICAL_DEPLOY_LOCK_FILE = tmp_path / "deploy.lock"
    state = {
        "consecutive_failures": 2,
        "recoveries": [],
        "last_recovery_at": 0.0,
        "recovery_blocked": False,
        "recovery_actions": [],
    }
    state.update(overrides)
    module._save_state(state)
    return state


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_recovery_only_recreates_the_unhealthy_backend_service(tmp_path, monkeypatch):
    module = _load_cutover_module("verify_bounded_recovery_single_test")
    _seed_state(module, tmp_path)
    calls = []

    def fake_compose(*args, **kwargs):
        calls.append(args)
        return _Result(0)

    monkeypatch.setattr(module, "_compose", fake_compose)
    monkeypatch.setattr(
        module, "_service_health", lambda *args, **kwargs: (True, "healthy")
    )
    monkeypatch.setattr(
        module, "health_snapshot", lambda *args, **kwargs: _snapshot("healthy")
    )
    ok, reason = module.maybe_recover(
        module.CANONICAL_PROJECT_DIR,
        module.CANONICAL_ENV_FILE,
        _snapshot("unhealthy"),
    )
    assert ok is True
    assert reason == "recovered"
    assert len(calls) == 1
    assert list(calls[0][2:]) == SINGLE_SERVICE_COMMAND
    state = module._load_state()
    assert len(state["recoveries"]) == 1
    assert state["recovery_actions"][-1]["result"] == "recovered"
    assert state["recovery_actions"][-1]["target"] == "waterfall-backend"


def test_recovery_never_issues_down_or_full_stack_up(tmp_path, monkeypatch):
    module = _load_cutover_module("verify_bounded_recovery_never_test")
    calls = []

    def fake_compose(*args, **kwargs):
        calls.append(args)
        return _Result(0)

    monkeypatch.setattr(module, "_compose", fake_compose)
    monkeypatch.setattr(
        module, "_service_health", lambda *args, **kwargs: (True, "healthy")
    )
    monkeypatch.setattr(
        module, "health_snapshot", lambda *args, **kwargs: _snapshot("healthy")
    )
    degraded = _snapshot("unhealthy")
    degraded["services"]["prometheus"] = "unhealthy"
    scenarios = [
        _snapshot("unhealthy"),
        _snapshot("missing"),
        {"healthy": False},
        degraded,
    ]
    for snap in scenarios:
        _seed_state(module, tmp_path)
        ok, reason = module.maybe_recover(
            module.CANONICAL_PROJECT_DIR,
            module.CANONICAL_ENV_FILE,
            snap,
        )
        assert ok is True
        assert reason == "recovered"
    assert len(calls) == len(scenarios)
    for argv in calls:
        assert "down" not in argv
        assert "--remove-orphans" not in argv
        assert list(argv[2:]) == SINGLE_SERVICE_COMMAND


def test_recovery_does_nothing_when_only_other_services_are_unhealthy(tmp_path, monkeypatch):
    module = _load_cutover_module("verify_bounded_recovery_other_test")
    _seed_state(module, tmp_path)

    def compose_must_not_run(*args, **kwargs):
        raise AssertionError(
            "recovery must not run compose when the backend is healthy"
        )

    monkeypatch.setattr(module, "_compose", compose_must_not_run)
    snap = _snapshot("healthy")
    snap["services"]["prometheus"] = "missing"
    snap["healthy"] = False
    ok, reason = module.maybe_recover(
        module.CANONICAL_PROJECT_DIR,
        module.CANONICAL_ENV_FILE,
        snap,
    )
    assert ok is False
    assert reason == "non_backend_unhealthy"
    # Non-backend failures must not count toward the backend recovery
    # threshold: a later first backend failure must still wait for
    # repeated backend failures instead of triggering an immediate
    # recreate (Codex P2, PR #70). The seed sets consecutive_failures=2.
    assert module._load_state()["consecutive_failures"] == 0


def test_recovery_attempt_limit_is_enforced(tmp_path, monkeypatch):
    module = _load_cutover_module("verify_bounded_recovery_limit_test")
    now = time.time()
    _seed_state(
        module,
        tmp_path,
        consecutive_failures=3,
        recoveries=[now - 60, now - 120, now - 180],
        last_recovery_at=now - 700,
    )

    def compose_must_not_run(*args, **kwargs):
        raise AssertionError(
            "recovery must not run once the attempt budget is exhausted"
        )

    monkeypatch.setattr(module, "_compose", compose_must_not_run)
    ok, reason = module.maybe_recover(
        module.CANONICAL_PROJECT_DIR,
        module.CANONICAL_ENV_FILE,
        _snapshot("unhealthy"),
    )
    assert ok is False
    assert reason == "recovery_attempts_exhausted"
    assert module._load_state()["recovery_blocked"] is True


def test_persistently_unhealthy_backend_ends_in_reported_failure_not_teardown(tmp_path, monkeypatch):
    module = _load_cutover_module("verify_bounded_recovery_persistent_test")
    calls = []

    def fake_compose(*args, **kwargs):
        calls.append(args)
        return _Result(1)

    monkeypatch.setattr(module, "_compose", fake_compose)

    def reseed():
        prior = module._load_state()
        _seed_state(
            module,
            tmp_path,
            consecutive_failures=2,
            last_recovery_at=0.0,
            recoveries=prior.get("recoveries", []),
            recovery_actions=prior.get("recovery_actions", []),
        )

    # Three failed attempts, each after three fresh consecutive failures.
    for _ in range(3):
        reseed()
        ok, reason = module.maybe_recover(
            module.CANONICAL_PROJECT_DIR,
            module.CANONICAL_ENV_FILE,
            _snapshot("unhealthy"),
        )
        assert ok is False
        assert reason == "recovery_command_failed"
    assert len(calls) == 3
    # Fourth run: budget exhausted, no further command is issued.
    reseed()
    ok, reason = module.maybe_recover(
        module.CANONICAL_PROJECT_DIR,
        module.CANONICAL_ENV_FILE,
        _snapshot("unhealthy"),
    )
    assert ok is False
    assert reason == "recovery_attempts_exhausted"
    assert len(calls) == 3
    assert module._load_state()["recovery_blocked"] is True
    # Fifth run: latched, still no command.
    ok, reason = module.maybe_recover(
        module.CANONICAL_PROJECT_DIR,
        module.CANONICAL_ENV_FILE,
        _snapshot("unhealthy"),
    )
    assert ok is False
    assert reason == "recovery_blocked_persistent_failure"
    assert len(calls) == 3
    # Every issued command was the single-service backend recreate.
    for argv in calls:
        assert "down" not in argv
        assert "--remove-orphans" not in argv
        assert list(argv[2:]) == SINGLE_SERVICE_COMMAND
    actions = module._load_state()["recovery_actions"]
    assert len(actions) == 3
    assert all(
        action["target"] == "waterfall-backend"
        and action["result"] == "recovery_command_failed"
        for action in actions
    )


def test_recovery_verifies_backend_healthy_before_success(tmp_path, monkeypatch):
    module = _load_cutover_module("verify_bounded_recovery_verify_test")
    _seed_state(module, tmp_path)
    monkeypatch.setattr(module, "RECOVERY_VERIFY_TIMEOUT_SECONDS", 30)
    monkeypatch.setattr(module, "RECOVERY_VERIFY_INTERVAL_SECONDS", 0)
    calls = []

    def fake_compose(*args, **kwargs):
        calls.append(args)
        return _Result(0)

    monkeypatch.setattr(module, "_compose", fake_compose)
    polls = {"n": 0}

    def fake_service_health(*args, **kwargs):
        polls["n"] += 1
        if polls["n"] < 3:
            return False, "unhealthy"
        return True, "healthy"

    monkeypatch.setattr(module, "_service_health", fake_service_health)
    monkeypatch.setattr(
        module, "health_snapshot", lambda *args, **kwargs: _snapshot("healthy")
    )
    ok, reason = module.maybe_recover(
        module.CANONICAL_PROJECT_DIR,
        module.CANONICAL_ENV_FILE,
        _snapshot("unhealthy"),
    )
    assert ok is True
    assert reason == "recovered"
    assert polls["n"] == 3
    assert len(calls) == 1


def test_recovery_reports_unhealthy_when_backend_never_recovers(tmp_path, monkeypatch):
    module = _load_cutover_module("verify_bounded_recovery_never_test")
    _seed_state(module, tmp_path)
    monkeypatch.setattr(module, "RECOVERY_VERIFY_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(module, "RECOVERY_VERIFY_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(module, "_compose", lambda *args, **kwargs: _Result(0))
    monkeypatch.setattr(
        module, "_service_health", lambda *args, **kwargs: (False, "unhealthy")
    )
    monkeypatch.setattr(
        module, "health_snapshot", lambda *args, **kwargs: _snapshot("unhealthy")
    )
    ok, reason = module.maybe_recover(
        module.CANONICAL_PROJECT_DIR,
        module.CANONICAL_ENV_FILE,
        _snapshot("unhealthy"),
    )
    assert ok is False
    assert reason == "recovery_unhealthy"
    action = module._load_state()["recovery_actions"][-1]
    assert action["backend_healthy_after"] is False


def test_recovery_clears_block_once_healthy(tmp_path):
    module = _load_cutover_module("verify_bounded_recovery_unblock_test")
    now = time.time()
    _seed_state(
        module,
        tmp_path,
        consecutive_failures=5,
        recoveries=[now - 60, now - 120, now - 180],
        last_recovery_at=now - 60,
        recovery_blocked=True,
    )
    ok, reason = module.maybe_recover(
        module.CANONICAL_PROJECT_DIR,
        module.CANONICAL_ENV_FILE,
        _snapshot("healthy"),
    )
    assert ok is True
    assert reason == "healthy"
    state = module._load_state()
    assert state["recovery_blocked"] is False
    assert state["consecutive_failures"] == 0


def test_recovery_source_never_contains_full_stack_command() -> None:
    text = (ROOT / "scripts/verify_production_cutover.py").read_text(encoding="utf-8")
    assert '"up", "-d", "--remove-orphans"' not in text
    assert '"down"' not in text
    assert '"--no-deps"' in text
    assert '"--force-recreate"' in text
    assert 'RECOVERY_SERVICE = "waterfall-backend"' in text
