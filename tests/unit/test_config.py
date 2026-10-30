from pathlib import Path

import pytest
from pydantic import ValidationError

from leadops.config import Settings

VALID_URL = "https://example-org.my.salesforce.com"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SF_DOMAIN_URL", "SF_CLIENT_ID", "SF_CLIENT_SECRET", "SF_API_VERSION"):
        monkeypatch.delenv(name, raising=False)


def make_settings(**overrides: str) -> Settings:
    values = {
        "sf_domain_url": VALID_URL,
        "sf_client_id": "client-id",
        "sf_client_secret": "client-secret",
        **overrides,
    }
    return Settings(_env_file=None, **values)


@pytest.mark.parametrize(
    "url",
    [
        "https://login.salesforce.com",
        "https://example.salesforce.com",
        "https://example.my.salesforce.com.evil.test",
        "https://evil.test/.my.salesforce.com",
        "https://example.my.salesforce.com@evil.test",
        "https://user@example.my.salesforce.com",
        "https://my.salesforce.com",
        "https://.my.salesforce.com",
        "https://example.my.salesforce.com/services",
        "http://example.my.salesforce.com",
        "example.my.salesforce.com",
    ],
)
def test_rejects_url_that_is_not_https_my_domain(url: str) -> None:
    with pytest.raises(ValidationError, match="SF_DOMAIN_URL"):
        make_settings(sf_domain_url=url)


@pytest.mark.parametrize(
    "url",
    [
        VALID_URL,
        f"{VALID_URL}/",
        "https://EXAMPLE-ORG.my.salesforce.com",
    ],
)
def test_normalises_valid_my_domain_url(url: str) -> None:
    assert make_settings(sf_domain_url=url).sf_domain_url == VALID_URL


def test_accepts_developer_edition_my_domain() -> None:
    url = "https://example-dev-ed.develop.my.salesforce.com"
    assert make_settings(sf_domain_url=url).sf_domain_url == url


def test_rejects_missing_client_secret() -> None:
    with pytest.raises(ValidationError, match="sf_client_secret"):
        Settings(_env_file=None, sf_domain_url=VALID_URL, sf_client_id="client-id")


def test_empty_client_secret_in_env_file_counts_as_missing(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"SF_DOMAIN_URL={VALID_URL}\nSF_CLIENT_ID=client-id\nSF_CLIENT_SECRET=\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="sf_client_secret"):
        Settings(_env_file=env_file)


def test_loads_values_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SF_DOMAIN_URL", VALID_URL)
    monkeypatch.setenv("SF_CLIENT_ID", "client-id")
    monkeypatch.setenv("SF_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("GMAIL_LEAD_QUERY", "label:custom")

    settings = Settings(_env_file=None)

    assert settings.sf_client_secret.get_secret_value() == "client-secret"
    assert settings.gmail_lead_query == "label:custom"


def test_defaults() -> None:
    settings = make_settings()

    assert settings.gmail_credentials_path == Path("secrets/gmail_credentials.json")
    assert settings.gmail_token_path == Path("secrets/gmail_token.json")
    assert settings.gmail_lead_query == "label:leadops-inbound"
    assert settings.sf_api_version is None


def test_secrets_are_hidden_from_repr() -> None:
    settings = make_settings()

    assert "client-secret" not in repr(settings)
    assert "client-id" not in repr(settings)


def test_validation_error_does_not_echo_input() -> None:
    with pytest.raises(ValidationError) as exc_info:
        make_settings(sf_domain_url="https://secret-value.example.test")

    assert "secret-value" not in str(exc_info.value)


@pytest.mark.parametrize(("value", "expected"), [("62.0", "62.0"), ("v62.0", "62.0")])
def test_accepts_api_version(value: str, expected: str) -> None:
    assert make_settings(sf_api_version=value).sf_api_version == expected


def test_rejects_malformed_api_version() -> None:
    with pytest.raises(ValidationError, match="SF_API_VERSION"):
        make_settings(sf_api_version="62.0/../../evil")
