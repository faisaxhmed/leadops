"""Access to the Salesforce org over the REST API.

Reads: SOQL queries, counts and describes. Writes: create-only inserts of Lead and Task
records, and nothing else. There is no update, upsert or delete operation. The adapter
does not check authorization; the CRM server's execution gate does that before calling
create_record.

Writes are classified by what is known about their effect:
- SalesforceWriteFailed: nothing was written. Either the request was never sent (bad
  fields, or authentication or the key-field check failed first) or Salesforce rejected
  it with a 4xx response (validation errors, DUPLICATE_VALUE, DUPLICATES_DETECTED).
- SalesforceWriteUncertain: the request may have been applied. Timeouts, transport
  errors, 5xx and other unexpected responses, and 2xx responses without a usable record
  ID. The caller reconciles by idempotency key before any retry.

A create sets the record's unique External ID key, so Salesforce rejects a second
record with the same key (DUPLICATE_VALUE) instead of updating the first one. Before
the first create for an object, its key field is described and must be an External ID
with unique=true; otherwise the write is refused without being sent.
"""

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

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


class SalesforceWriteFailed(SalesforceAPIError):
    """A create was refused or never sent; nothing was written."""


class SalesforceWriteUncertain(SalesforceAPIError):
    """A create may or may not have been applied; reconcile by key before any retry."""


WritableObject = Literal["Lead", "Task"]

# The only objects LeadOps writes, their idempotency key fields and the only fields a
# create may set. Id is never settable, so a create cannot address an existing record.
KEY_FIELDS: dict[WritableObject, str] = {
    "Lead": "LeadOps_Key__c",
    "Task": "LeadOps_Action_Key__c",
}
CREATE_FIELDS: dict[WritableObject, frozenset[str]] = {
    "Lead": frozenset(
        {"FirstName", "LastName", "Company", "Email", "LeadSource", "Status", "LeadOps_Key__c"}
    ),
    "Task": frozenset({"WhoId", "Subject", "Priority", "Status", "LeadOps_Action_Key__c"}),
}
_ID_PREFIXES: dict[WritableObject, str] = {"Lead": "00Q", "Task": "00T"}
_KEY_PATTERN = re.compile(r"[a-z0-9][a-z0-9:_-]{0,63}")
_RECORD_ID = re.compile(r"[A-Za-z0-9]{18}")


@dataclass(frozen=True)
class KeyFieldStatus:
    """Describe attributes of an idempotency key field."""

    exists: bool
    unique: bool
    external_id: bool
    case_sensitive: bool | None

    @property
    def enforces_uniqueness(self) -> bool:
        return self.exists and self.unique and self.external_id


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
        self._unique_keys_confirmed: set[str] = set()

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

        response = self._send_authorized("GET", path, params=params)
        if response.status_code == 401:
            logger.info("Salesforce access token rejected; authenticating again")
            self.authenticate()
            response = self._send_authorized("GET", path, params=params)

        if not response.is_success:
            raise _to_api_error(response)
        return _json_body(response)

    def _send_authorized(
        self, method: str, path: str, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> httpx.Response:
        return self._send(
            method,
            f"{self._instance_url}{path}",
            headers={"Authorization": f"Bearer {self._access_token}", **(headers or {})},
            **kwargs,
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

    def key_field_status(self, sobject: WritableObject) -> KeyFieldStatus:
        """Describe the idempotency key field of a writable object."""
        name = KEY_FIELDS[sobject]
        fields = self.describe_sobject(sobject).get("fields", [])
        field = next((f for f in fields if isinstance(f, dict) and f.get("name") == name), None)
        if field is None:
            return KeyFieldStatus(False, False, False, None)
        return KeyFieldStatus(
            exists=True,
            unique=field.get("unique") is True,
            external_id=field.get("externalId") is True,
            case_sensitive=field.get("caseSensitive"),
        )

    def _require_unique_key(self, sobject: WritableObject) -> None:
        # Only a confirmed result is cached, so a field fixed in Setup is picked up by
        # the next write without a restart.
        if sobject in self._unique_keys_confirmed:
            return
        if not self.key_field_status(sobject).enforces_uniqueness:
            raise SalesforceWriteFailed(
                None,
                "KEY_FIELD_NOT_UNIQUE",
                f"{sobject}.{KEY_FIELDS[sobject]} is not a unique External ID",
            )
        self._unique_keys_confirmed.add(sobject)

    def create_record(
        self,
        sobject: WritableObject,
        fields: Mapping[str, str],
        *,
        allow_duplicate_save: bool = False,
    ) -> str:
        """Insert one new Lead or Task and return its record ID.

        fields must contain the object's idempotency key and only allowed fields.
        allow_duplicate_save is sent in the duplicate rule header for Leads (D15).
        Raises SalesforceWriteFailed when nothing was written and
        SalesforceWriteUncertain when the outcome is unknown.
        """
        _check_create_fields(sobject, fields, allow_duplicate_save)
        try:
            self._require_unique_key(sobject)
            if self._access_token is None:
                self.authenticate()
            path = f"/services/data/v{self.api_version}/sobjects/{sobject}/"
        except SalesforceWriteFailed:
            raise
        except SalesforceAPIError as exc:
            # Raised before the create was sent.
            raise SalesforceWriteFailed(exc.status_code, exc.error_code, exc.message) from exc

        headers: dict[str, str] = {}
        if sobject == "Lead":
            allow = "true" if allow_duplicate_save else "false"
            headers["Sforce-Duplicate-Rule-Header"] = f"allowSave={allow}"
        body = dict(fields)
        response = self._post_create(path, body, headers)
        if response.status_code == 401:
            # A 401 is returned before the request is processed, so sending it once more
            # with a new token cannot create a second record.
            logger.info("Salesforce access token rejected; authenticating again")
            try:
                self.authenticate()
            except SalesforceAPIError as exc:
                raise SalesforceWriteFailed(exc.status_code, exc.error_code, exc.message) from exc
            response = self._post_create(path, body, headers)
        return _created_id(sobject, response)

    def _post_create(
        self, path: str, body: dict[str, str], headers: dict[str, str]
    ) -> httpx.Response:
        try:
            return self._send_authorized("POST", path, headers=headers, json=body)
        except SalesforceAPIError as exc:
            raise SalesforceWriteUncertain(None, exc.error_code, exc.message) from exc

    def find_by_key(self, sobject: WritableObject, key: str) -> list[dict[str, Any]]:
        """Records whose idempotency key equals key, with their create fields.

        Read-only, for reconciliation. At most 2 records are returned, enough to tell
        none, one and more than one apart.
        """
        if sobject not in KEY_FIELDS:
            raise ValueError(f"Records of type {sobject} are not written by LeadOps")
        if not _KEY_PATTERN.fullmatch(key):
            raise ValueError("Invalid idempotency key")
        fields = ["Id", *sorted(CREATE_FIELDS[sobject])]
        soql = (
            f"SELECT {', '.join(fields)} FROM {sobject} "
            f"WHERE {KEY_FIELDS[sobject]} = '{escape_soql_string(key)}' LIMIT 2"
        )
        return [{name: record.get(name) for name in fields} for record in self.query(soql)]


def _check_create_fields(
    sobject: WritableObject, fields: Mapping[str, str], allow_duplicate_save: bool
) -> None:
    if sobject not in KEY_FIELDS:
        raise ValueError(f"Records of type {sobject} cannot be created")
    unknown = set(fields) - CREATE_FIELDS[sobject]
    if unknown:
        raise ValueError(f"Fields not allowed on {sobject} create: {', '.join(sorted(unknown))}")
    if any(not isinstance(value, str) for value in fields.values()):
        raise ValueError("Field values must be strings")
    if not _KEY_PATTERN.fullmatch(fields.get(KEY_FIELDS[sobject], "")):
        raise ValueError(f"{KEY_FIELDS[sobject]} must be a valid idempotency key")
    if allow_duplicate_save and sobject != "Lead":
        raise ValueError("allow_duplicate_save applies to Leads only")


def _created_id(sobject: WritableObject, response: httpx.Response) -> str:
    status = response.status_code
    if 400 <= status < 500:
        error = _to_api_error(response)
        raise SalesforceWriteFailed(status, error.error_code, error.message)
    if not 200 <= status < 300:
        error = _to_api_error(response)
        raise SalesforceWriteUncertain(status, error.error_code, error.message)
    try:
        body = response.json()
    except ValueError:
        body = None
    record_id = body.get("id") if isinstance(body, dict) else None
    if (
        not isinstance(record_id, str)
        or not _RECORD_ID.fullmatch(record_id)
        or not record_id.startswith(_ID_PREFIXES[sobject])
        or body.get("success") is not True
    ):
        raise SalesforceWriteUncertain(status, "INVALID_RESPONSE", "Create response had no ID")
    logger.info("Salesforce %s created", sobject)
    return record_id
