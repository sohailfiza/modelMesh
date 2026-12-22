"""Environment-driven configuration.

Values come from environment variables. Secrets can be provided as files in ``SECRETS_DIR``
(Docker secrets convention: one file per field name, e.g. ``/run/secrets/jwt_secret``).
"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_DEV_SECRET = "dev-insecure-change-me-dev-insecure-change-me"  # noqa: S105


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,  # `KEY=` in .env or compose means "unset", not ""
        secrets_dir=os.environ.get("SECRETS_DIR") or None,
    )

    env: Literal["dev", "test", "prod"] = "dev"
    app_name: str = "modelmesh"
    version: str = "0.1.0"

    # --- Database -------------------------------------------------------------------------
    database_url: str = "postgresql+asyncpg://modelmesh:modelmesh@localhost:5432/modelmesh"
    database_pool_size: int = Field(default=10, ge=1)
    database_max_overflow: int = Field(default=10, ge=0)
    database_pool_timeout_s: float = Field(default=5.0, gt=0)
    database_echo: bool = False
    # Row-level security for tenant-scoped sessions (needs migration 0008 and the role grant).
    database_tenant_rls: bool = True
    # Write gateway request logs after the response is sent (see RequestLogWriter). Off by
    # default: measured, it saves ~3 ms at low load but costs ~10% throughput at saturation, and
    # a synchronous write means a response is only sent once its usage row is committed.
    request_log_background: bool = False
    # Keep below DATABASE_POOL_SIZE so background writes never starve request handling.
    request_log_max_pending: int = Field(default=8, ge=1)

    # --- Redis ----------------------------------------------------------------------------
    redis_url: str = "redis://localhost:6380/0"  # docker compose publishes Redis on 6380
    redis_key_prefix: str = "mm:"
    redis_socket_timeout_s: float = Field(default=1.0, gt=0)

    # --- Security -------------------------------------------------------------------------
    jwt_secret: SecretStr = SecretStr(_INSECURE_DEV_SECRET)
    jwt_previous_secret: SecretStr | None = None
    jwt_issuer: str = "modelmesh"
    jwt_access_ttl_s: int = Field(default=900, ge=60)
    refresh_token_ttl_s: int = Field(default=14 * 24 * 3600, ge=3600)
    refresh_cookie_secure: bool = True
    api_key_pepper: SecretStr = SecretStr(_INSECURE_DEV_SECRET)
    api_key_env_label: Literal["live", "test"] = "live"
    api_key_auth_cache_ttl_s: int = Field(default=30, ge=0)
    allow_signup: bool = False
    login_max_attempts_per_minute: int = Field(default=10, ge=1)

    # --- HTTP -----------------------------------------------------------------------------
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])
    max_request_body_bytes: int = Field(default=1_048_576, ge=1024)
    trust_proxy_headers: bool = False
    # Reverse proxies in front of the API that each append to X-Forwarded-For (nginx = 1). The
    # client address is the entry that many places from the right; entries further left are
    # client-supplied and never trusted.
    trusted_proxy_hops: int = Field(default=1, ge=1, le=10)

    # --- Providers ------------------------------------------------------------------------
    # A provider is enabled only when its API key is set. Keys never leave the backend.
    openai_api_key: SecretStr | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openai_organization: str | None = None
    openai_project: str | None = None
    anthropic_api_key: SecretStr | None = None
    anthropic_base_url: str = "https://api.anthropic.com"
    anthropic_version: str = "2023-06-01"
    anthropic_default_max_tokens: int = Field(default=4096, ge=1)
    gemini_api_key: SecretStr | None = None
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    # None means: enabled everywhere except ENV=prod.
    mock_provider_enabled: bool | None = None
    provider_connect_timeout_s: float = Field(default=5.0, gt=0)
    provider_read_timeout_s: float = Field(default=120.0, gt=0)
    provider_write_timeout_s: float = Field(default=30.0, gt=0)
    provider_pool_timeout_s: float = Field(default=5.0, gt=0)
    provider_max_connections: int = Field(default=100, ge=1)
    provider_max_keepalive_connections: int = Field(default=20, ge=0)

    # --- Gateway, routing and reliability (LLD §4-5) ---
    catalog_cache_ttl_s: float = Field(default=10.0, ge=0)
    policy_cache_ttl_s: float = Field(default=5.0, ge=0)
    request_deadline_s: float = Field(default=120.0, gt=0)
    stream_deadline_s: float = Field(default=300.0, gt=0)
    stream_heartbeat_s: float = Field(default=15.0, gt=0)
    retry_max_attempts_per_candidate: int = Field(default=2, ge=1, le=5)
    retry_max_total_attempts: int = Field(default=4, ge=1, le=10)
    retry_base_delay_s: float = Field(default=0.25, ge=0)
    retry_max_delay_s: float = Field(default=4.0, ge=0)
    retry_max_retry_after_s: float = Field(default=10.0, ge=0)
    breaker_window_s: int = Field(default=60, ge=10)
    breaker_min_calls: int = Field(default=10, ge=1)
    breaker_failure_rate: float = Field(default=0.5, gt=0, le=1)
    breaker_recovery_s: float = Field(default=30.0, gt=0)
    breaker_max_recovery_s: float = Field(default=300.0, gt=0)
    breaker_half_open_max_probes: int = Field(default=3, ge=1)
    breaker_half_open_successes: int = Field(default=2, ge=1)
    idempotency_ttl_s: int = Field(default=86_400, ge=60)
    idempotency_lock_ttl_s: int = Field(default=600, ge=10)

    # --- Rate limits and budgets (LLD §7) ---
    rate_limits_enabled: bool = True
    limit_cache_ttl_s: float = Field(default=5.0, ge=0)
    concurrency_lease_s: int = Field(default=600, ge=10)
    budget_cache_ttl_s: float = Field(default=5.0, ge=0)
    budget_reservation_grace_s: float = Field(default=60.0, ge=0)
    # Background maintenance (reservation reaper, budget reconciliation) inside the API process.
    maintenance_enabled: bool = True
    budget_reaper_interval_s: float = Field(default=30.0, gt=0)
    budget_reconcile_interval_s: float = Field(default=300.0, gt=0)

    # --- Response cache (LLD §8) ---
    cache_default_mode: Literal["off", "exact", "semantic"] = "exact"
    cache_default_ttl_s: int = Field(default=3600, ge=1, le=7 * 86_400)
    cache_semantic_threshold: float = Field(default=0.95, ge=0.5, le=1.0)
    cache_semantic_max_temperature: float = Field(default=0.3, ge=0, le=2)
    cache_config_ttl_s: float = Field(default=5.0, ge=0)
    # fastembed (local ONNX, default) | hash (lexical; tests/dev only) | none (semantic off)
    embedding_provider: Literal["fastembed", "hash", "none"] = "fastembed"
    embedding_cache_dir: str | None = None
    embedding_warmup: bool = True

    # --- Prompts and experiments (LLD §10-11) ---
    # How long other processes may keep serving a moved prompt label or an experiment's old
    # status; the process that made the change applies it immediately.
    prompt_cache_ttl_s: float = Field(default=5.0, ge=0)
    experiment_cache_ttl_s: float = Field(default=5.0, ge=0)
    experiment_expiry_interval_s: float = Field(default=60.0, gt=0)

    # --- Background worker and job queue (LLD §13) ---
    worker_concurrency: int = Field(default=2, ge=1, le=32)  # jobs run at once per worker
    worker_poll_interval_s: float = Field(default=1.0, gt=0)
    job_lease_s: float = Field(default=60.0, ge=5)
    worker_recurring_enabled: bool = True  # schedule budget/cache maintenance jobs
    cache_purge_interval_s: float = Field(default=600.0, gt=0)
    retention_purge_interval_s: float = Field(default=3600.0, gt=0)
    worker_metrics_port: int = Field(default=9101, ge=0, le=65535)  # 0 = no metrics server

    # --- Observability --------------------------------------------------------------------
    log_level: str = "INFO"
    log_json: bool = True
    otel_exporter_otlp_endpoint: str | None = None
    otel_service_name: str = "modelmesh-api"

    @property
    def mock_provider_active(self) -> bool:
        if self.mock_provider_enabled is None:
            return self.env != "prod"
        return self.mock_provider_enabled

    @model_validator(mode="after")
    def _reject_insecure_secrets_in_prod(self) -> Settings:
        if self.env != "prod":
            return self
        for name in ("jwt_secret", "api_key_pepper"):
            value: SecretStr = getattr(self, name)
            raw = value.get_secret_value()
            if raw == _INSECURE_DEV_SECRET or len(raw) < 32:
                raise ValueError(f"{name} must be set to a random value of >= 32 chars in prod")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
