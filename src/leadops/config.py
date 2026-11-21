"""Application settings loaded from the environment or a .env file."""

import re
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_SF_HOST_SUFFIX = ".my.salesforce.com"

Effort = Literal["low", "medium", "high", "xhigh", "max"]

# A small, fast model is enough for extracting a few fields from one email; Anthropic
# lists Claude Haiku 5.5 for high-volume extraction. Change it with
# ANTHROPIC_EXTRACTION_MODEL; the model must support structured outputs.
DEFAULT_EXTRACTION_MODEL = "claude-haiku-5-5"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    gmail_credentials_path: Path = Path("secrets/gmail_credentials.json")
    gmail_token_path: Path = Path("secrets/gmail_token.json")
    gmail_lead_query: str = "label:leadops-inbound"

    sf_domain_url: str
    sf_client_id: SecretStr
    sf_client_secret: SecretStr
    sf_api_version: str | None = None

    @field_validator("sf_domain_url")
    @classmethod
    def validate_sf_domain_url(cls, value: str) -> str:
        # Salesforce rejects the client credentials flow on login.salesforce.com,
        # so only an org's My Domain host is accepted.
        parts = urlsplit(value)
        host = parts.hostname or ""
        if parts.scheme != "https":
            raise ValueError("SF_DOMAIN_URL must use https")
        if not host.endswith(_SF_HOST_SUFFIX) or host == _SF_HOST_SUFFIX:
            raise ValueError(f"SF_DOMAIN_URL host must end with {_SF_HOST_SUFFIX}")
        if parts.netloc.lower() != host or parts.path not in ("", "/") or parts.query:
            raise ValueError("SF_DOMAIN_URL must contain only the scheme and host")
        return f"https://{host}"

    @field_validator("sf_api_version")
    @classmethod
    def validate_sf_api_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not re.fullmatch(r"v?\d+\.\d+", value):
            raise ValueError("SF_API_VERSION must look like 62.0")
        return value.removeprefix("v")


class ExtractionSettings(BaseSettings):
    """Claude API settings for lead extraction, read from ANTHROPIC_* variables.

    Kept apart from Settings, which requires the Salesforce variables that an
    extraction call does not need. The API key is a SecretStr, so it is masked in
    repr and validation errors and only read where the client is built.
    """

    model_config = SettingsConfigDict(
        env_prefix="ANTHROPIC_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    api_key: SecretStr
    extraction_model: str = Field(DEFAULT_EXTRACTION_MODEL, pattern=r"^[a-z0-9][a-z0-9.\-]*$")
    extraction_effort: Effort = "low"
    # Covers thinking as well as the JSON answer.
    extraction_max_tokens: int = Field(4096, ge=1024, le=64000)
    # Upper limit for the second attempt after a response was cut off at max_tokens; that
    # attempt uses twice extraction_max_tokens, never more than this.
    extraction_max_tokens_cap: int = Field(8192, ge=1024, le=64000)
    extraction_timeout_seconds: float = Field(60.0, gt=0, le=600)
    # Retries the SDK makes for connection errors, timeouts, 408, 409, 429 and 5xx.
    # They are not extraction attempts.
    extraction_transport_retries: int = Field(2, ge=0, le=5)

    @model_validator(mode="after")
    def check_token_cap(self) -> Self:
        if self.extraction_max_tokens_cap < self.extraction_max_tokens:
            raise ValueError("ANTHROPIC_EXTRACTION_MAX_TOKENS_CAP must be at least max_tokens")
        return self


# Reply drafting starts on the same small model as extraction; Haiku and Sonnet are to be
# compared on labelled drafts before a production choice. Change it with
# ANTHROPIC_DRAFTING_MODEL; the model must support structured outputs.
DEFAULT_DRAFTING_MODEL = "claude-haiku-5-5"


class DraftingSettings(BaseSettings):
    """Claude API settings for reply drafting, read from ANTHROPIC_* variables."""

    model_config = SettingsConfigDict(
        env_prefix="ANTHROPIC_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    api_key: SecretStr
    drafting_model: str = Field(DEFAULT_DRAFTING_MODEL, pattern=r"^[a-z0-9][a-z0-9.\-]*$")
    drafting_effort: Effort = "medium"
    # Covers thinking as well as the JSON answer.
    drafting_max_tokens: int = Field(4096, ge=1024, le=64000)
    # Budget for the second attempt after a cut-off: twice max_tokens, never above this.
    drafting_max_tokens_cap: int = Field(8192, ge=1024, le=64000)
    drafting_timeout_seconds: float = Field(60.0, gt=0, le=600)
    drafting_transport_retries: int = Field(2, ge=0, le=5)

    @model_validator(mode="after")
    def check_token_cap(self) -> Self:
        if self.drafting_max_tokens_cap < self.drafting_max_tokens:
            raise ValueError("ANTHROPIC_DRAFTING_MAX_TOKENS_CAP must be at least max_tokens")
        return self


class ApprovalSettings(BaseSettings):
    """Approval settings, read from LEADOPS_* variables.

    An authorization is valid for approval_ttl_hours after it is granted. The value can
    be shortened but never set above 24 hours.
    """

    model_config = SettingsConfigDict(
        env_prefix="LEADOPS_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    approval_ttl_hours: int = Field(24, ge=1, le=24)


class SyncSettings(BaseSettings):
    """Limits of one "Sync now" run, read from LEADOPS_SYNC_* variables.

    sync_list_limit message IDs are listed at most, and at most sync_max_messages new
    ones are processed (each costs Claude API calls); the rest wait for the next run.
    """

    model_config = SettingsConfigDict(
        env_prefix="LEADOPS_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    sync_max_messages: int = Field(10, ge=1, le=25)
    sync_list_limit: int = Field(50, ge=1, le=100)

    @model_validator(mode="after")
    def _max_within_list(self) -> "SyncSettings":
        if self.sync_max_messages > self.sync_list_limit:
            raise ValueError("sync_max_messages must not exceed sync_list_limit")
        return self


class StoreSettings(BaseSettings):
    """Location of the action database, read from LEADOPS_DB_PATH."""

    model_config = SettingsConfigDict(
        env_prefix="LEADOPS_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    db_path: Path = Path("data/leadops.db")


class ApiSettings(BaseSettings):
    """The web application's port (LEADOPS_API_PORT) and the directory of the built
    frontend it serves (LEADOPS_FRONTEND_DIR). The address is always 127.0.0.1 and is
    not configurable."""

    model_config = SettingsConfigDict(
        env_prefix="LEADOPS_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    api_port: int = Field(8000, ge=1024, le=65535)
    frontend_dir: Path = Path("frontend/dist")
