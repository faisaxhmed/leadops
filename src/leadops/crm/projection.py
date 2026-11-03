"""Reduce Salesforce records to the fields CRM tools may return.

Projection builds each result from an explicit field list, so contact details and
free-text fields never leave the CRM server even if a query selects them.
"""

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

RecordType = Literal["Lead", "Contact", "Account"]
Criterion = Literal["email", "email_domain", "company", "name"]


class SearchMatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    record_id: str
    record_type: RecordType
    account_id: str | None
    company_name: str | None
    status: str | None
    last_activity_date: date | None
    matched_criteria: list[Criterion]


def _related_name(record: dict[str, Any], relationship: str) -> str | None:
    related = record.get(relationship)
    return related.get("Name") if isinstance(related, dict) else None


def project_search_match(sobject: str, record: dict[str, Any], criterion: Criterion) -> SearchMatch:
    """Project one search query result found by criterion.

    For Accounts, status is the account Type. Only Contacts have an account_id.
    """
    account_id = None
    if sobject == "Lead":
        company_name, status = record.get("Company"), record.get("Status")
    elif sobject == "Contact":
        company_name, status = _related_name(record, "Account"), None
        account_id = record.get("AccountId")
    elif sobject == "Account":
        company_name, status = record.get("Name"), record.get("Type")
    else:
        raise ValueError("Unsupported sObject for search results")

    return SearchMatch(
        record_id=record["Id"],
        record_type=sobject,
        account_id=account_id,
        company_name=company_name,
        status=status,
        last_activity_date=record.get("LastActivityDate"),
        matched_criteria=[criterion],
    )
