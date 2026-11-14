"""Validated CRM search criteria and the SOQL queries built from them."""

from dataclasses import dataclass
from typing import Self

from pydantic import BaseModel, ValidationError, field_validator, model_validator

from leadops.integrations.salesforce_adapter import escape_soql_string

FREE_DOMAINS = {
    "gmail.com",
    "outlook.com",
    "hotmail.com",
    "yahoo.com",
    "icloud.com",
}


class SearchValidationError(ValueError):
    def __init__(self, field: str, problem: str) -> None:
        self.field = field
        self.problem = problem
        super().__init__(f"{field}: {problem}")


def reject_controls(value: str) -> None:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("contains control characters")


class SearchCriteria(BaseModel):
    email: str | None = None
    email_domain: str | None = None
    company: str | None = None
    name: str | None = None

    @field_validator("email", "email_domain", "company", "name")
    @classmethod
    def normalize(cls, value: str | None) -> str | None:
        if value is None:
            return None

        reject_controls(value)
        value = value.strip()

        return value or None

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str | None) -> str | None:
        if value is None:
            return None

        value = value.lower()

        if len(value) > 254 or value.count("@") != 1:
            raise ValueError("invalid email")

        local, domain = value.split("@")

        if not local or not domain or "." not in domain:
            raise ValueError("invalid email")

        return value

    @field_validator("email_domain")
    @classmethod
    def validate_email_domain(cls, value: str | None) -> str | None:
        if value is None:
            return None

        value = value.lower()

        if (
            "@" in value
            or "." not in value
            or any(not (char.isascii() and (char.isalnum() or char in "-.")) for char in value)
        ):
            raise ValueError("invalid email domain")

        if value in FREE_DOMAINS:
            raise ValueError("free email domain not allowed")

        return value

    @field_validator("company", "name")
    @classmethod
    def validate_text(cls, value: str | None) -> str | None:
        if value is None:
            return None

        if not 2 <= len(value) <= 100:
            raise ValueError("must contain 2 to 100 characters")

        return value

    @model_validator(mode="after")
    def require_search_field(self) -> Self:
        if not any((self.email, self.email_domain, self.company, self.name)):
            raise ValueError("at least one search field required")

        return self


# Prepare database searches
@dataclass(frozen=True)
class SoqlQuery:
    """One SOQL query against a single Salesforce object."""

    sobject: str
    soql: str


def parse_search_criteria(**raw: object) -> SearchCriteria:
    try:
        return SearchCriteria(**raw)
    except ValidationError as exc:
        errors = exc.errors()
        location = errors[0]["loc"]
        field = str(location[0]) if location else "search"

    raise SearchValidationError(field, "invalid input") from None


def build_search_queries(criteria: SearchCriteria) -> list[SoqlQuery]:
    """Build the SOQL queries for validated criteria.

    Requirements:
    - Every input value is escaped with escape_soql_string.
    - email: exact match on Lead and Contact email.
    - email_domain: email addresses ending in the domain, on Lead and Contact.
    - company: contains-match on Lead company and Account name.
    - name: contains-match on Lead and Contact name.
    - "%" and "_" in input values match literally, never as wildcards.
    - Every query ends with LIMIT 10.
    - Only these fields are selected:
      - Lead: Id, Company, Status, LastActivityDate
      - Contact: Id, AccountId, Account.Name, LastActivityDate
      - Account: Id, Name, Type, LastActivityDate

    Criteria are queried in the order email, email_domain, company, name, giving one
    query per criterion per object. No Salesforce request is made.
    """
    queries: list[SoqlQuery] = []
    if criteria.email:
        value = escape_soql_string(criteria.email)
        queries += [_query(sobject, f"Email = '{value}'") for sobject in ("Lead", "Contact")]
    if criteria.email_domain:
        # "@" anchors the match to the whole domain, so bryggen.no never matches notbryggen.no.
        pattern = f"%@{_like_literal(criteria.email_domain)}"
        queries += [_query(sobject, f"Email LIKE '{pattern}'") for sobject in ("Lead", "Contact")]
    if criteria.company:
        pattern = f"%{_like_literal(criteria.company)}%"
        queries += [
            _query("Lead", f"Company LIKE '{pattern}'"),
            _query("Account", f"Name LIKE '{pattern}'"),
        ]
    if criteria.name:
        pattern = f"%{_like_literal(criteria.name)}%"
        queries += [_query(sobject, f"Name LIKE '{pattern}'") for sobject in ("Lead", "Contact")]
    return queries


_SEARCH_LIMIT = 10
_SELECTED_FIELDS = {
    "Lead": "Id, Company, Status, LastActivityDate",
    "Contact": "Id, AccountId, Account.Name, LastActivityDate",
    "Account": "Id, Name, Type, LastActivityDate",
}


def _like_literal(value: str) -> str:
    """Escape a value for a SOQL LIKE pattern so that % and _ match literally."""
    # escape_soql_string runs first because it doubles backslashes: run afterwards, it
    # would turn the wildcard escapes added here into literal backslashes.
    return escape_soql_string(value).replace("%", "\\%").replace("_", "\\_")


def _query(sobject: str, condition: str) -> SoqlQuery:
    return SoqlQuery(
        sobject,
        f"SELECT {_SELECTED_FIELDS[sobject]} FROM {sobject} WHERE {condition} "
        f"LIMIT {_SEARCH_LIMIT}",
    )
