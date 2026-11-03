"""Read-only access to the Salesforce org over the REST API."""

import logging
import re
from typing import Any

import httpx

from leadops.config import Settings

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 10.0
_SOQL_ESCAPES = str.maketrans(
    {
        "\\": "\\\\",
        "'": "\\'",
        '"': '\\"',
        "\n": "\\n",
        "\r": "\\r",
        "\t": "\\t",
        "\b": "\\b",
        "\f": "\\f",
    }
)


class SalesforceAPIError(Exception):
    """A Salesforce request failed. status_code is None if no response was received."""

    def __init__(self, status_code: int | None, error_code: str, message: str) -> None:
        super().__init__(f"{error_code} (HTTP {status_code}): {message}")
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


def escape_soql_string(value: str) -> str:
    """Escape a value for use inside a single-quoted SOQL string literal.

    LIKE wildcards (% and _) are not escaped: they are only special in LIKE patterns.
    """
    return value.translate(_SOQL_ESCAPES)


def _to_api_error(response: httpx.Response) -> SalesforceAPIError:
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None

    if isinstance(body, list) and body and isinstance(body[0], dict):
        return SalesforceAPIError(
            status, body[0].get("errorCode", "UNKNOWN"), body[0].get("message", "")
        )
    if isinstance(body, dict) and "error" in body:
        return SalesforceAPIError(status, body["error"], body.get("error_description", ""))
    return SalesforceAPIError(status, "UNKNOWN", f"Unexpected HTTP {status} response")


def _json_body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise SalesforceAPIError(
            response.status_code, "INVALID_RESPONSE", "Response was not valid JSON"
        ) from exc


class SalesforceAdapter:
    def __init__(self, settings: Settings, client: httpx.Client | None = None) -> None:
        self._settings = settings
        self._client = client or httpx.Client()
        self._access_token: str | None = None
        self._instance_url: str | None = None
        self._api_version = settings.sf_api_version

    def close(self) -> None:
        self._client.close()

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return self._client.request(method, url, timeout=_TIMEOUT_SECONDS, **kwargs)
        except httpx.TimeoutException as exc:
            raise SalesforceAPIError(None, "TIMEOUT", f"{method} request timed out") from exc
        except httpx.TransportError as exc:
            raise SalesforceAPIError(
                None, "TRANSPORT_ERROR", f"{method} request failed: {type(exc).__name__}"
            ) from exc

    def authenticate(self) -> None:
        """Fetch an access token with the OAuth 2.0 client credentials flow."""
        response = self._send(
            "POST",
            f"{self._settings.sf_domain_url}/services/oauth2/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self._settings.sf_client_id.get_secret_value(),
                "client_secret": self._settings.sf_client_secret.get_secret_value(),
            },
        )
        if not response.is_success:
            raise _to_api_error(response)

        body = _json_body(response)
        try:
            self._access_token = body["access_token"]
            self._instance_url = body["instance_url"].rstrip("/")
        except (KeyError, TypeError, AttributeError) as exc:
            raise SalesforceAPIError(
                response.status_code, "INVALID_TOKEN_RESPONSE", "Token response was incomplete"
            ) from exc
        logger.info("Authenticated with Salesforce")

    def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        if self._access_token is None:
            self.authenticate()

        response = self._send_authorized(path, params)
        if response.status_code == 401:
            logger.info("Salesforce access token rejected; authenticating again")
            self.authenticate()
            response = self._send_authorized(path, params)

        if not response.is_success:
            raise _to_api_error(response)
        return _json_body(response)

    def _send_authorized(self, path: str, params: dict[str, str] | None) -> httpx.Response:
        return self._send(
            "GET",
            f"{self._instance_url}{path}",
            params=params,
            headers={"Authorization": f"Bearer {self._access_token}"},
        )

    @property
    def instance_url(self) -> str:
        if self._instance_url is None:
            self.authenticate()
        return self._instance_url

    @property
    def api_version(self) -> str:
        """The configured API version, or the latest one the org offers."""
        if self._api_version is None:
            versions = self._get("/services/data/")
            if not versions:
                raise SalesforceAPIError(None, "INVALID_RESPONSE", "No API versions were returned")
            latest = max(versions, key=lambda v: tuple(int(n) for n in v["version"].split(".")))
            self._api_version = latest["version"]
        return self._api_version

    def query(self, soql: str) -> list[dict[str, Any]]:
        """Run a SOQL query and return the records from every result page."""
        page = self._get(f"/services/data/v{self.api_version}/query", {"q": soql})
        records = list(page["records"])
        while next_url := page.get("nextRecordsUrl"):
            page = self._get(next_url)
            records.extend(page["records"])
        logger.info("Salesforce query returned %d records", len(records))
        return records

    def count(self, soql: str) -> int:
        """Run a SELECT COUNT() query and return the number of matching records."""
        page = self._get(f"/services/data/v{self.api_version}/query", {"q": soql})
        return page["totalSize"]

    def describe_sobject(self, name: str) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
            raise ValueError("Invalid sObject name")
        return self._get(f"/services/data/v{self.api_version}/sobjects/{name}/describe")
