from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    log_level: str = "INFO"
    environment: str = "production"
    registry_db_path: str = "/app/data/waterfall_registry.db"
    # Exact OCI build revision injected by the release build. A missing or
    # malformed value remains unavailable scientific provenance.
    source_revision: str | None = None
    backtest_artifact_hmac_key: str | None = None

    # Safety boundary: WaterfallHunter remains SIGNAL_ONLY and never places orders.
    live_trading_enabled: bool = False

    # Strict Score V2 AND gate (Phase 5). Default OFF: the gate must not
    # silently change live decisions before the evidence pipeline flows
    # post-deploy. Activation is a separate explicit decision; turning it
    # on only ever removes signals, never adds them.
    score_v2_gate_enabled: bool = False

    # Temporary, explicitly versioned signal-discovery profile. It never
    # enables order placement and its outcomes remain calibration-pending.
    experimental_pretrigger_enabled: bool = False
    experimental_pretrigger_threshold: float = 45.0

    # LBank execution shadow observation. This feature is observational only:
    # no scan eligibility mutation, hunter-state mutation, trading action, or
    # Telegram signal generation. Default OFF so adding the code cannot
    # silently increase production LBank request volume.
    lbank_execution_shadow_enabled: bool = False
    lbank_execution_shadow_batch_size: int = 16
    lbank_execution_shadow_interval_seconds: float = 60.0
    lbank_execution_shadow_success_recheck_seconds: float = 1800.0
    lbank_execution_shadow_failure_recheck_seconds: float = 600.0

    # Optional Telegram command bot. Credentials alone never authorize
    # durable STRICT signal delivery. Signal delivery requires both the
    # explicit delivery gate and a positive release cutover timestamp.
    telegram_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_signal_delivery_enabled: bool = False
    telegram_signal_delivery_cutover_at: int | None = None

    # Optional Gemini advisory. Model availability is tied to the configured
    # Google AI project and may change independently of this application.
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-flash-lite-latest"

    # Optional local Ollama advisory. "auto" (default) prefers Gemini when a
    # key is set and falls back to the local Ollama model otherwise; "ollama"
    # forces the local model and "gemini" forces Gemini. The advisory is
    # observational only and never changes a decision.
    ai_provider: str = "auto"
    ollama_base_url: str = "http://ollama:11434"
    ollama_model: str = "qwen2.5:0.5b"

    # Optional secondary provider for exact exchange/pair futures derivatives.
    coinglass_api_key: str | None = None
    coinglass_base_url: str = "https://open-api-v4.coinglass.com"

    # DEX data is discovery context only. A contract mapping is required so a
    # CEX ticker is never guessed to be an unrelated on-chain token.
    dexscreener_enabled: bool = False
    dexscreener_token_map_json: str = "{}"

    etherscan_api_key: str | None = None
    solscan_api_key: str | None = None
    onchain_large_transfer_usd: float = 100_000.0


settings = Settings()
