"""Validated CRM search criteria and the SOQL queries built from them."""

from dataclasses import dataclass

from pydantic import BaseModel


class SearchValidationError(ValueError):
    """Search input was rejected.

    Attributes:
        field: Name of the offending field, such as "email" or "company".
        problem: Short description of what is wrong.

    The message, the attributes and any traceback rendered for this error name the
    field and the problem only. They never contain the rejected input value.
    """

    field: str
    problem: str

    def __init__(self, field: str, problem: str) -> None:
        raise NotImplementedError


class SearchCriteria(BaseModel):
    """Criteria for a CRM search. Every field is optional, but at least one must be given.

    Requirements:
    - At least one field is non-empty after trimming whitespace.
    - email: exactly one "@", a non-empty local part, a domain containing a dot, at most
      254 characters. Stored lowercase.
    - email_domain: no "@", contains a dot, only letters, digits, hyphens and dots.
      Stored lowercase. The free-mail domains gmail.com, outlook.com, hotmail.com,
      yahoo.com and icloud.com are rejected.
    - company and name: 2 to 100 characters.
    - No field may contain control characters.
    - Invalid input raises SearchValidationError naming the field and the problem,
      without echoing the input.

    Build criteria from untrusted input with parse_search_criteria, not by calling the
    model directly.
    """

    email: str | None = None
    email_domain: str | None = None
    company: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class SoqlQuery:
    """One SOQL query against a single Salesforce object."""

    sobject: str
    soql: str


def parse_search_criteria(**raw: object) -> SearchCriteria:
    """Build SearchCriteria from untrusted input.

    This is the only supported way to create criteria from input that has not been
    validated. Every rejection raises SearchValidationError (field and problem only).
    A pydantic ValidationError, or the rejected input value, never escapes from this
    function, including through exception chaining.
    """
    raise NotImplementedError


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
    """
    raise NotImplementedError
