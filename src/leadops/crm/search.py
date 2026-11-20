"""Validated CRM search criteria and the SOQL queries built from them."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Self

from pydantic import BaseModel, ValidationError, field_validator, model_validator

from leadops.email_address import parse_domain, parse_email
from leadops.integrations.salesforce_adapter import escape_soql_string

# Public email providers, in ASCII form. A domain search on one of these would match
# unrelated people, so email_domain rejects them. Not exhaustive.
FREE_DOMAINS = {
    "gmail.com",
    "googlemail.com",
    "outlook.com",
    "outlook.no",
    "hotmail.com",
    "hotmail.co.uk",
    "hotmail.no",
    "live.com",
    "live.no",
    "msn.com",
    "yahoo.com",
    "yahoo.co.uk",
    "yahoo.no",
    "ymail.com",
    "icloud.com",
    "me.com",
    "mac.com",
    "aol.com",
    "proton.me",
    "protonmail.com",
    "pm.me",
    "gmx.com",
    "gmx.net",
    "gmx.de",
    "web.de",
    "mail.com",
    "zoho.com",
    "yandex.com",
    "yandex.ru",
    "mail.ru",
    "online.no",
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

        # InvalidEmailError is a ValueError, so Pydantic reports it as a validation
        # error; parse_search_criteria then hides the message from the caller.
        return parse_email(value).normalized

    @field_validator("email_domain")
    @classmethod
    def validate_email_domain(cls, value: str | None) -> str | None:
        if value is None:
            return None

        # Unicode and punycode input give the same normalized domain; the free-domain
        # check uses the ASCII form so that both spellings are caught.
        domain = parse_domain(value)

        if domain.ascii_domain in FREE_DOMAINS:
            raise ValueError("free email domain not allowed")

        return domain.domain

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

    An internationalized domain may be stored in either Unicode or ASCII (punycode)
    form, so email and email_domain match both forms, joined with OR in the same
    query. Values with an ASCII domain give a single condition.
    """
    queries: list[SoqlQuery] = []
    if criteria.email:
        address = parse_email(criteria.email)
        condition = _any_of(
            f"Email = '{escape_soql_string(form)}'"
            for form in (address.normalized, address.identity)
        )
        queries += [_query(sobject, condition) for sobject in ("Lead", "Contact")]
    if criteria.email_domain:
        domain = parse_domain(criteria.email_domain)
        # "@" anchors the match to the whole domain, so bryggen.no never matches notbryggen.no.
        condition = _any_of(
            f"Email LIKE '%@{_like_literal(form)}'" for form in (domain.domain, domain.ascii_domain)
        )
        queries += [_query(sobject, condition) for sobject in ("Lead", "Contact")]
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


# Records returned per query (one criterion, one object). A query that returns this
# many may have been cut off, so callers must treat its results as incomplete.
SEARCH_LIMIT = 10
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


def _any_of(conditions: Iterable[str]) -> str:
    """One condition, or several distinct ones joined with OR in parentheses."""
    unique = list(dict.fromkeys(conditions))
    return unique[0] if len(unique) == 1 else f"({' OR '.join(unique)})"


def _query(sobject: str, condition: str) -> SoqlQuery:
    return SoqlQuery(
        sobject,
        f"SELECT {_SELECTED_FIELDS[sobject]} FROM {sobject} WHERE {condition} LIMIT {SEARCH_LIMIT}",
    )
