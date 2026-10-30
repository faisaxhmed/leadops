"""Application settings loaded from the environment or a .env file."""

import re
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_SF_HOST_SUFFIX = ".my.salesforce.com"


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
