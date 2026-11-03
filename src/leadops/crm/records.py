"""Projected reads of single CRM records and their open activity."""

import re
from datetime import date
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from leadops.crm.projection import RecordType
from leadops.integrations.salesforce_adapter import escape_soql_string

MAX_CONTACT_NAMES = 10
MAX_TASK_SUBJECTS = 5
MAX_SUBJECT_LENGTH = 60

_ID_PREFIXES: dict[str, RecordType] = {"00Q": "Lead", "003": "Contact", "001": "Account"}
_RECORD_FIELDS: dict[RecordType, str] = {
    "Lead": "Id, Name, Company, Status, Industry, LeadSource, LastActivityDate",
    "Contact": "Id, Name, Account.Name, LastActivityDate",
    "Account": (
        "Id, Name, Type, Industry, LastActivityDate, "
        f"(SELECT Name FROM Contacts ORDER BY Name LIMIT {MAX_CONTACT_NAMES})"
    ),
}
# Tasks link to people through WhoId and to accounts through WhatId.
_TASK_LINK_FIELD: dict[RecordType, str] = {"Lead": "WhoId", "Contact": "WhoId", "Account": "WhatId"}


class CrmQueries(Protocol):
    def query(self, soql: str) -> list[dict[str, Any]]: ...

    def count(self, soql: str) -> int: ...


class RecordNotFoundError(LookupError):
    pass


class CrmRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    record_id: str
    record_type: RecordType
    company_name: str | None
    status: str | None
    industry: str | None
    lead_source: str | None
    contact_names: list[str]
    last_activity_date: date | None


class CrmActivity(BaseModel):
    model_config = ConfigDict(frozen=True)

    record_id: str
    open_task_count: int
    open_task_subjects: list[str]
    last_activity_date: date | None


def record_type_for_id(record_id: str) -> RecordType:
    """Return the object type of a Lead, Contact or Account ID; reject anything else."""
    if not re.fullmatch(r"[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?", record_id):
        raise ValueError("record_id must be a 15 or 18 character Salesforce ID")
    record_type = _ID_PREFIXES.get(record_id[:3])
    if record_type is None:
        raise ValueError("record_id must belong to a Lead, Contact or Account")
    return record_type


def _fetch_one(crm: CrmQueries, record_type: RecordType, fields: str, record_id: str) -> dict:
    records = crm.query(
        f"SELECT {fields} FROM {record_type} WHERE Id = '{escape_soql_string(record_id)}' LIMIT 1"
    )
    if not records:
        raise RecordNotFoundError(f"No {record_type} record has this ID")
    return records[0]


def _contact_names(record_type: RecordType, record: dict[str, Any]) -> list[str]:
    if record_type == "Account":
        contacts = record.get("Contacts") or {}
        return [contact["Name"] for contact in contacts.get("records", []) if contact.get("Name")]
    return [record["Name"]] if record.get("Name") else []


def get_record(crm: CrmQueries, record_id: str) -> CrmRecord:
    record_type = record_type_for_id(record_id)
    record = _fetch_one(crm, record_type, _RECORD_FIELDS[record_type], record_id)

    if record_type == "Lead":
        company_name = record.get("Company")
    elif record_type == "Contact":
        account = record.get("Account")
        company_name = account.get("Name") if isinstance(account, dict) else None
    else:
        company_name = record.get("Name")

    return CrmRecord(
        record_id=record["Id"],
        record_type=record_type,
        company_name=company_name,
        status=record.get("Status") if record_type == "Lead" else record.get("Type"),
        industry=record.get("Industry"),
        lead_source=record.get("LeadSource"),
        contact_names=_contact_names(record_type, record)[:MAX_CONTACT_NAMES],
        last_activity_date=record.get("LastActivityDate"),
    )


def get_activity(crm: CrmQueries, record_id: str) -> CrmActivity:
    record_type = record_type_for_id(record_id)
    record = _fetch_one(crm, record_type, "Id, LastActivityDate", record_id)

    open_tasks = (
        f"FROM Task WHERE {_TASK_LINK_FIELD[record_type]} = '{escape_soql_string(record_id)}' "
        "AND IsClosed = false"
    )
    subjects = crm.query(
        f"SELECT Subject {open_tasks} ORDER BY ActivityDate ASC NULLS LAST "
        f"LIMIT {MAX_TASK_SUBJECTS}"
    )
    return CrmActivity(
        record_id=record["Id"],
        open_task_count=crm.count(f"SELECT COUNT() {open_tasks}"),
        open_task_subjects=[(task.get("Subject") or "")[:MAX_SUBJECT_LENGTH] for task in subjects],
        last_activity_date=record.get("LastActivityDate"),
    )
