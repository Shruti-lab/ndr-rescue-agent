"""Runtime configuration. All values come from environment variables or a local .env; nothing is hardcoded."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_FORBIDDEN_BIND_HOSTS = {"0.0.0.0", "::", "0:0:0:0:0:0:0:0", ""}  # nosec B104
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _require_https(value: str | None, name: str) -> str | None:
    if not value:
        return None
    parsed = urlparse(value)
    if parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in _LOCAL_HOSTS):
        return value.rstrip("/")
    raise ValueError(f"{name} must use https")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,  # `KEY=` copied from .env.example means unset, not an empty secret
        hide_input_in_errors=True,  # validation errors must never echo secret values
    )

    # TMS. The key is optional: eval hooks supply their own key per request.
    tms_base_url: str | None = None
    tms_api_key: SecretStr | None = None
    tms_rate_per_min: int = Field(default=24, ge=1, le=30)  # TMS allows 30; stay under it

    # Ops console shared token (pilot auth). The console refuses to start without it.
    console_token: SecretStr | None = None

    # Optional LLM fallback (Groq is OpenAI-compatible). Without a key the agent runs rules-only.
    llm_api_key: SecretStr | None = None
    llm_endpoint: str | None = None
    llm_model: str = "llama-3.1-8b-instant"

    # Per-brand tone, allowed actions and languages (G2). A missing file means defaults for every brand.
    brands_path: str = "config/brands.yaml"

    # Background poller over the paginated NDR feed. Off by default: turning it on starts a conversation
    # for every open NDR the TMS key can see (a 2,000 backlog on a fresh sandbox tenant).
    poller_enabled: bool = False
    poll_interval_min: int = Field(default=15, ge=1)

    eval_hooks: bool = False
    bind_host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    reminder_after_min: int = Field(default=30, ge=1)
    handoff_after_min: int = Field(default=120, ge=1)
    db_path: str = "var/ndr_agent.db"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("bind_host")
    @classmethod
    def _no_wildcard_bind(cls, v: str) -> str:
        v = v.strip()
        if v in _FORBIDDEN_BIND_HOSTS:
            raise ValueError("BIND_HOST must be localhost or a specific internal IP, never all interfaces")
        return v

    @field_validator("tms_base_url")
    @classmethod
    def _tms_https(cls, v: str | None) -> str | None:
        return _require_https(v, "TMS_BASE_URL")

    @field_validator("llm_endpoint")
    @classmethod
    def _llm_https(cls, v: str | None) -> str | None:
        return _require_https(v, "LLM_ENDPOINT")

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_level(cls, v: object) -> object:
        return v.upper() if isinstance(v, str) else v

    @field_validator("console_token")
    @classmethod
    def _strong_console_token(cls, v: SecretStr | None) -> SecretStr | None:
        if v is not None and len(v.get_secret_value()) < 24:
            raise ValueError("CONSOLE_TOKEN must be at least 24 characters")
        return v

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key and self.llm_endpoint)

    def secret(self, name: str) -> str | None:
        """Unwrap a SecretStr field at the point of use (never log the result)."""
        value = getattr(self, name)
        return value.get_secret_value() if value else None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
