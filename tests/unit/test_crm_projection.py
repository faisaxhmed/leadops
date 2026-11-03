import pytest

from leadops.crm.projection import project_search_match

PROJECTED_KEYS = {
    "record_id",
    "record_type",
    "account_id",
    "company_name",
    "status",
    "last_activity_date",
    "matched_criteria",
}
SENSITIVE = {
    "Email": "lars.berg@fjordline-dental.no",
    "Phone": "+47 05 00 00 01",
    "MobilePhone": "+47 000 00 001",
    "Description": "Private note about the customer",
    "FirstName": "Lars",
    "LastName": "Berg",
}


def test_lead_match_keeps_only_projected_fields() -> None:
    record = {
        "attributes": {"type": "Lead"},
        "Id": "00Q000000000001AAA",
        "Name": "Ingvild Larsen",
        "Company": "Bryggen Consulting",
        "Status": "Open - Not Contacted",
        "LastActivityDate": "2026-10-01",
        **SENSITIVE,
    }

    match = project_search_match("Lead", record, "company")

    assert set(match.model_dump()) == PROJECTED_KEYS
    assert match.record_type == "Lead"
    assert match.account_id is None
    assert match.matched_criteria == ["company"]
    assert match.company_name == "Bryggen Consulting"
    assert match.status == "Open - Not Contacted"
    assert str(match.last_activity_date) == "2026-10-01"
    dumped = match.model_dump_json()
    assert "Ingvild" not in dumped
    assert all(value not in dumped for value in SENSITIVE.values())


def test_contact_match_uses_account_name_and_drops_the_person() -> None:
    record = {
        "Id": "003000000000001AAA",
        "AccountId": "001000000000001AAA",
        "Account": {"attributes": {"type": "Account"}, "Name": "Fjordline Dental"},
        "Name": "Lars Berg",
        "LastActivityDate": None,
        **SENSITIVE,
    }

    match = project_search_match("Contact", record, "name")

    assert set(match.model_dump()) == PROJECTED_KEYS
    assert match.account_id == "001000000000001AAA"
    assert match.company_name == "Fjordline Dental"
    assert match.status is None
    assert match.matched_criteria == ["name"]
    dumped = match.model_dump_json()
    assert "Lars" not in dumped
    assert all(value not in dumped for value in SENSITIVE.values())


def test_contact_without_account_has_no_company_name() -> None:
    match = project_search_match(
        "Contact", {"Id": "003000000000002AAA", "AccountId": None, "Account": None}, "name"
    )

    assert match.company_name is None
    assert match.account_id is None


def test_account_match_reports_type_as_status() -> None:
    record = {"Id": "001000000000001AAA", "Name": "Fjordline Dental", "Type": "Customer"}

    match = project_search_match("Account", {**record, **SENSITIVE}, "company")

    assert match.company_name == "Fjordline Dental"
    assert match.status == "Customer"
    assert match.account_id is None
    assert match.last_activity_date is None


def test_unsupported_object_is_rejected() -> None:
    with pytest.raises(ValueError):
        project_search_match("Opportunity", {"Id": "006000000000001AAA"}, "company")
