from typing import Any

import pytest

from leadops.crm.records import (
    MAX_CONTACT_NAMES,
    MAX_SUBJECT_LENGTH,
    RecordNotFoundError,
    get_activity,
    get_record,
    record_type_for_id,
)

LEAD_ID = "00Q000000000001AAA"
CONTACT_ID = "003000000000001AAA"
ACCOUNT_ID = "001000000000001AAA"
CONTACT_DETAILS = {
    "Email": "lars.berg@fjordline-dental.no",
    "Phone": "+47 05 00 00 01",
    "Description": "Private note about the customer",
}


class FakeCrm:
    def __init__(self, rows: dict[str, list[dict[str, Any]]], count: int = 0) -> None:
        self.rows = rows
        self.total = count
        self.queries: list[str] = []

    def query(self, soql: str) -> list[dict[str, Any]]:
        self.queries.append(soql)
        sobject = soql.split(" FROM ")[-1].split()[0]
        return self.rows.get(sobject, [])

    def count(self, soql: str) -> int:
        self.queries.append(soql)
        return self.total


@pytest.mark.parametrize(
    ("record_id", "record_type"),
    [
        (LEAD_ID, "Lead"),
        (CONTACT_ID, "Contact"),
        (ACCOUNT_ID, "Account"),
        ("00Q000000000001", "Lead"),
    ],
)
def test_record_type_comes_from_the_id_prefix(record_id: str, record_type: str) -> None:
    assert record_type_for_id(record_id) == record_type


@pytest.mark.parametrize(
    "record_id",
    ["006000000000001AAA", "00Q0000000001", "00Q000000000001AAAB", "00Q' OR Id != '0000", ""],
)
def test_other_ids_are_rejected(record_id: str) -> None:
    with pytest.raises(ValueError) as info:
        record_type_for_id(record_id)
    if record_id:
        assert record_id not in str(info.value)


def test_lead_record_is_projected() -> None:
    lead = {
        "Id": LEAD_ID,
        "Name": "Ingvild Larsen",
        "Company": "Bryggen Consulting",
        "Status": "Working - Contacted",
        "Industry": "Consulting",
        "LeadSource": "Web",
        "LastActivityDate": "2026-10-01",
        **CONTACT_DETAILS,
    }
    crm = FakeCrm({"Lead": [lead]})

    record = get_record(crm, LEAD_ID)

    assert record.record_type == "Lead"
    assert record.company_name == "Bryggen Consulting"
    assert record.status == "Working - Contacted"
    assert record.contact_names == ["Ingvild Larsen"]
    assert all(value not in record.model_dump_json() for value in CONTACT_DETAILS.values())
    assert f"WHERE Id = '{LEAD_ID}'" in crm.queries[0]
    assert not any(field in crm.queries[0] for field in CONTACT_DETAILS)


def test_account_record_lists_contact_names_only() -> None:
    contacts = [{"Name": f"Person {n}", **CONTACT_DETAILS} for n in range(MAX_CONTACT_NAMES + 2)]
    account = {
        "Id": ACCOUNT_ID,
        "Name": "Fjordline Dental",
        "Type": "Customer",
        "Contacts": {"totalSize": len(contacts), "records": contacts},
    }

    record = get_record(FakeCrm({"Account": [account]}), ACCOUNT_ID)

    assert record.company_name == "Fjordline Dental"
    assert record.status == "Customer"
    assert record.contact_names == [f"Person {n}" for n in range(MAX_CONTACT_NAMES)]
    assert all(value not in record.model_dump_json() for value in CONTACT_DETAILS.values())


def test_contact_record_uses_account_name() -> None:
    contact = {"Id": CONTACT_ID, "Name": "Lars Berg", "Account": {"Name": "Fjordline Dental"}}

    record = get_record(FakeCrm({"Contact": [contact]}), CONTACT_ID)

    assert record.company_name == "Fjordline Dental"
    assert record.status is None
    assert record.contact_names == ["Lars Berg"]


def test_missing_record_raises_not_found() -> None:
    with pytest.raises(RecordNotFoundError):
        get_record(FakeCrm({}), LEAD_ID)


@pytest.mark.parametrize(
    ("record_id", "sobject", "link_field"),
    [
        (LEAD_ID, "Lead", "WhoId"),
        (CONTACT_ID, "Contact", "WhoId"),
        (ACCOUNT_ID, "Account", "WhatId"),
    ],
)
def test_activity_counts_open_tasks_and_truncates_subjects(
    record_id: str, sobject: str, link_field: str
) -> None:
    crm = FakeCrm(
        {
            sobject: [{"Id": record_id, "LastActivityDate": "2026-09-30"}],
            "Task": [{"Subject": "Call back about " + "x" * 100}, {"Subject": None}],
        },
        count=7,
    )

    activity = get_activity(crm, record_id)

    assert activity.open_task_count == 7
    assert [len(subject) for subject in activity.open_task_subjects] == [MAX_SUBJECT_LENGTH, 0]
    assert str(activity.last_activity_date) == "2026-09-30"
    task_queries = [soql for soql in crm.queries if "FROM Task" in soql]
    assert task_queries
    assert all(f"{link_field} = '{record_id}'" in soql for soql in task_queries)
    assert all("IsClosed = false" in soql for soql in task_queries)
