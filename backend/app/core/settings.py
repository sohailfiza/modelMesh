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

    # --- Observability --------------------------------------------------------------------
    log_level: str = "INFO"
    log_json: bool = True
    otel_exporter_otlp_endpoint: str | None = None
    otel_service_name: str = "modelmesh-api"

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
