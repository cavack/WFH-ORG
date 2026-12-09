from __future__ import annotations

import re
import importlib.util
from pathlib import Path

from waterfallhunter import main


ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SCRIPT = ROOT / "scripts" / "deploy_production.sh"


def _load_cutover_module():
    script = ROOT / "scripts" / "verify_production_cutover.py"
    spec = importlib.util.spec_from_file_location("verify_followup_regressions", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _main_deploy_sequence(text: str) -> str:
    return text.split('[[ "$WFH_DEPLOY_SHA"', maxsplit=1)[1]


def test_deterministic_entry_gate_runs_for_watch_and_fuel_rich_candidates(monkeypatch) -> None:
    calls = []

    def evaluate(symbol, orderbook, ticker):
        calls.append((symbol, orderbook, ticker))
        return True, {
            "deterministic_veto": True,
            "ai_observational_only": True,
            "ai_decision_critical": False,
        }

    monkeypatch.setattr(main.ai_veto, "evaluate_deterministic", evaluate)
    for state in ("WATCH", "FUEL-RICH"):
        metrics = {
            "orderbook": {"bids": [[1.0, 4.0]], "asks": [[1.1, 1.0]]},
            "ticker": {"last": 1.0},
        }
        returned_state, vetoed = main._apply_deterministic_entry_gate(
            "TESTUSDT", state, metrics
        )
        assert returned_state == state
        assert vetoed is True
        assert metrics["ai_advisory"]["deterministic_veto"] is True

    assert len(calls) == 2


def test_notification_delivery_ready_requires_top_level_healthy_state() -> None:
    module = _load_cutover_module()
    snapshot = {
        "healthy": False,
        "transport": {
            "configured": True,
            "worker_running": True,
            "probe": {
                "reachable": True,
                "bot_reachable": True,
                "chat_reachable": True,
            },
        },
    }
    assert module._notification_delivery_ready(snapshot) is False


def test_decision_terminal_renders_when_active_candidate_set_is_empty() -> None:
    page = (ROOT / "frontend/app/page.tsx").read_text(encoding="utf-8")
    assert "data !== null && rows.length > 0" not in page
    terminal_call = re.search(
        r"<DecisionTerminal\s+terminal=\{data\.decision_terminal\}\s+"
        r"candidates=\{data\.candidates as Record<string, Candidate>\}"
        r"(?:\s+nowSeconds=\{freshnessNow\})?\s*/>",
        page,
    )
    assert terminal_call is not None
    prefix = page[:terminal_call.start()][-180:]
    assert "data !== null" in prefix


def test_systemd_install_is_late_and_rollback_restores_host_integration() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "snapshot_host_integration_state()" in text
    assert "restore_host_integration_state()" in text
    main_sequence = _main_deploy_sequence(text)
    health_index = main_sequence.index("verify_running_signal_only")
    snapshot_index = main_sequence.index("snapshot_host_integration_state")
    install_index = main_sequence.index("install_systemd_units")
    assert health_index < snapshot_index < install_index

    cleanup = text.split("terminate_with_cleanup() {", maxsplit=1)[1].split(
        "on_error() {", maxsplit=1
    )[0]
    assert "restore_host_integration_state" in cleanup


def test_deploy_installs_validates_and_restores_canonical_nginx_edge() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "install_nginx_site()" in text
    assert "verify_public_edge()" in text

    helper = text.split("install_nginx_site() {", maxsplit=1)[1].split(
        "}\n", maxsplit=1
    )[0]
    assert "deploy/nginx/waterfallhunter.conf" in helper
    assert "/etc/nginx/sites-available/waterfallhunter.conf" in helper
    assert "/etc/nginx/sites-enabled/waterfallhunter.conf" in helper
    assert "nginx -t" in helper
    assert "systemctl reload nginx" in helper

    edge = text.split("verify_public_edge() {", maxsplit=1)[1].split(
        "}\n", maxsplit=1
    )[0]
    assert "https://103.75.197.116/dashboard/" in edge
    assert "curl" in edge
    # -k is intentional: the edge certificate is self-signed.
    assert " -k " in edge or " -k\n" in edge

    main_sequence = _main_deploy_sequence(text)
    health_index = main_sequence.index("verify_running_signal_only")
    nginx_index = main_sequence.index("install_nginx_site")
    edge_index = main_sequence.index("verify_public_edge")
    success_index = main_sequence.index(
        'cat > "${STATE_DIR}/last-successful-deploy.txt"'
    )
    assert health_index < nginx_index < edge_index < success_index

    cleanup = text.split("terminate_with_cleanup() {", maxsplit=1)[1].split(
        "on_error() {", maxsplit=1
    )[0]
    assert "restore_host_integration_state" in cleanup


def test_deploy_installs_self_signed_cert_and_basic_auth_before_nginx_test() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "install_nginx_tls_and_auth()" in text
    helper = text.split("install_nginx_tls_and_auth() {", maxsplit=1)[1].split(
        "}\n", maxsplit=1
    )[0]
    # Self-signed certificate for the IP edge (no domain for Let's Encrypt).
    assert "openssl req -x509" in helper
    assert '-subj "/CN=103.75.197.116"' in helper
    assert "subjectAltName=IP:103.75.197.116" in helper
    assert "/etc/nginx/ssl/waterfall.crt" in helper
    assert "/etc/nginx/ssl/waterfall.key" in helper
    assert "chmod 0600" in helper
    assert "chmod 0644" in helper
    # Basic-auth file copied verbatim from the host line file; fail closed
    # when the line file is missing or empty.
    assert "/etc/waterfallhunter/.htpasswd-line" in helper
    assert "/etc/nginx/.htpasswd-waterfall" in helper
    assert "cp --" in helper
    assert "root:www-data" in helper
    assert "0640" in helper
    assert "missing or empty" in helper
    # No htpasswd binary (none exists on the host) and no apache2-utils.
    assert "htpasswd -" not in text
    assert "apache2-utils" not in text
    site = text.split("install_nginx_site() {", maxsplit=1)[1].split(
        "}\n", maxsplit=1
    )[0]
    assert site.index("install_nginx_tls_and_auth") < site.index("nginx -t")


def test_deploy_validates_nginx_edge_prerequisites_before_mutation() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "assert_nginx_edge_prerequisites()" in text
    helper = text.split("assert_nginx_edge_prerequisites() {", maxsplit=1)[1].split(
        "}\n", maxsplit=1
    )[0]
    assert "/etc/waterfallhunter/.htpasswd-line" in helper
    assert "missing or empty" in helper
    sequence = _main_deploy_sequence(text)
    assert sequence.index("assert_nginx_edge_prerequisites") < sequence.index(
        "backup_database"
    )
    assert sequence.index("assert_nginx_edge_prerequisites") < sequence.index(
        "docker compose up -d"
    )


def test_deploy_exports_production_observability_urls() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert 'export WFH_GRAFANA_ROOT_URL="https://103.75.197.116:3001/"' in text
    assert 'export WFH_PROMETHEUS_EXTERNAL_URL="https://103.75.197.116:9090/"' in text
    assert 'export WFH_ALERTMANAGER_EXTERNAL_URL="https://103.75.197.116:9093/"' in text


def test_deploy_activates_canonical_systemd_units_before_final_success_certificate() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "activate_systemd_units()" in text
    helper = text.split("activate_systemd_units() {", maxsplit=1)[1].split("}\n", maxsplit=1)[0]
    assert "systemctl start waterfallhunter.service" in helper
    assert "systemctl start waterfallhunter-healthcheck.timer" in helper
    assert "systemctl is-active --quiet waterfallhunter.service" in helper
    assert "systemctl is-active --quiet waterfallhunter-healthcheck.timer" in helper
    snapshot = text.split("snapshot_host_integration_state() {", maxsplit=1)[1].split("restore_host_integration_state() {", maxsplit=1)[0]
    restore = text.split("restore_host_integration_state() {", maxsplit=1)[1].split("install_systemd_units() {", maxsplit=1)[0]
    assert "systemctl is-active" in snapshot
    assert "systemd-active" in snapshot
    assert "systemctl stop waterfallhunter-healthcheck.timer waterfallhunter.service" in restore
    assert "systemd-active" in restore
    main_sequence = _main_deploy_sequence(text)
    activation = main_sequence.index("activate_systemd_units")
    certificate = main_sequence.index('cat > "${STATE_DIR}/last-successful-deploy.txt"')
    assert activation < certificate


def test_deploy_cleans_staged_image_bundle_on_success_and_failure() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "cleanup_incoming_artifacts()" in text
    helper = text.split("cleanup_incoming_artifacts() {", maxsplit=1)[1].split("}\n", maxsplit=1)[0]
    assert '"${STATE_DIR}/incoming"' in helper
    assert "WFH_TESTED_IMAGE_BUNDLE" in helper
    cleanup = text.split("terminate_with_cleanup() {", maxsplit=1)[1].split("on_error() {", maxsplit=1)[0]
    assert "cleanup_incoming_artifacts" in cleanup
    main_sequence = _main_deploy_sequence(text)
    edge = main_sequence.index("verify_public_edge")
    cleanup_index = main_sequence.index("cleanup_incoming_artifacts", edge)
    certificate = main_sequence.index('cat > "${STATE_DIR}/last-successful-deploy.txt"')
    assert edge < cleanup_index < certificate


def test_collapsed_research_diagnostics_are_lazy_mounted() -> None:
    page = (ROOT / "frontend/app/page.tsx").read_text(encoding="utf-8")
    assert "const [researchOpen, setResearchOpen] = useState(false);" in page
    details = page.split('<details id="research"', maxsplit=1)[1]
    details = details.split('</details>', maxsplit=1)[0]
    assert "onToggle={(event) => setResearchOpen(event.currentTarget.open)}" in details
    assert "{researchOpen ? (" in details
    conditional = details.split("{researchOpen ? (", maxsplit=1)[1]
    assert "<OutcomeEvidence />" in conditional
    assert "<RecentSignals />" in conditional
    assert "<HistoricalOutcomes />" in conditional
    assert "<ProductionEvidence />" in conditional
    assert "<FeatureReplay />" in conditional
    assert "<LifecycleShadow />" in conditional
