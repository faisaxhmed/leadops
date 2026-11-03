"""Check the real Salesforce connection and the custom fields LeadOps depends on."""

import sys
from typing import Any
from urllib.parse import urlsplit

from leadops.config import Settings
from leadops.integrations.salesforce_adapter import SalesforceAdapter, SalesforceAPIError

from live_opt_in import NOT_CONFIRMED_EXIT_CODE, live_run_confirmed

_LEAD_QUERY = "SELECT Id, Name, Company, Status FROM Lead ORDER BY CreatedDate DESC LIMIT 5"
_LEAD_FIELD = "LeadOps_Key__c"
_TASK_FIELD = "LeadOps_Action_Key__c"
_VISIBILITY_FIX = "and make it visible to the app's Run As user (field-level security)"
_AUTH_FIX = (
    "check SF_DOMAIN_URL, SF_CLIENT_ID and SF_CLIENT_SECRET in .env, and that the External "
    "Client App has the client credentials flow enabled, a Run As user set, and the OAuth scope "
    "'Manage user data via APIs (api)' selected"
)


def _report(passed: bool, description: str, fix: str = "") -> bool:
    print(f"{'PASS' if passed else 'FAIL'}  {description}")
    if not passed and fix:
        print(f"      Fix: {fix}")
    return passed


def _fields_by_name(adapter: SalesforceAdapter, sobject: str) -> dict[str, dict[str, Any]]:
    return {field["name"]: field for field in adapter.describe_sobject(sobject)["fields"]}


def _check_leads(adapter: SalesforceAdapter) -> bool:
    records = adapter.query(_LEAD_QUERY)
    for record in records:
        print(f"      Lead {record['Id']} status={record['Status']}")
    return _report(True, f"Lead query returned {len(records)} records")


def _check_lead_field(adapter: SalesforceAdapter) -> bool:
    field = _fields_by_name(adapter, "Lead").get(_LEAD_FIELD)
    create_fix = (
        f"in Setup > Object Manager > Lead, create the text field {_LEAD_FIELD} with Unique and "
        f"External ID ticked, {_VISIBILITY_FIX}"
    )
    if field is None:
        return _report(False, f"Lead.{_LEAD_FIELD} exists", create_fix)
    results = [
        _report(True, f"Lead.{_LEAD_FIELD} exists"),
        _report(
            field["externalId"] is True,
            f"Lead.{_LEAD_FIELD} externalId=true",
            f"edit {_LEAD_FIELD} on Lead and tick External ID",
        ),
        _report(
            field["unique"] is True,
            f"Lead.{_LEAD_FIELD} unique=true",
            f"edit {_LEAD_FIELD} on Lead and tick Unique",
        ),
    ]
    return all(results)


def _check_task_field(adapter: SalesforceAdapter) -> bool:
    field = _fields_by_name(adapter, "Task").get(_TASK_FIELD)
    if field is None:
        return _report(
            False,
            f"Task.{_TASK_FIELD} exists",
            f"in Setup > Object Manager > Activity, create the text field {_TASK_FIELD} "
            f"{_VISIBILITY_FIX}",
        )
    results = [
        _report(True, f"Task.{_TASK_FIELD} exists"),
        _report(
            field["filterable"] is True,
            f"Task.{_TASK_FIELD} filterable=true",
            f"use a filterable field type such as Text for {_TASK_FIELD}",
        ),
    ]
    # Either value works: externalId only decides between upsert and query-before-create.
    print(f"INFO  Task.{_TASK_FIELD} externalId={str(field['externalId']).lower()}")
    return all(results)


def main() -> int:
    if not live_run_confirmed("the real Salesforce org"):
        return NOT_CONFIRMED_EXIT_CODE
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    adapter = SalesforceAdapter(Settings())
    try:
        try:
            print(f"Instance host: {urlsplit(adapter.instance_url).hostname}")
            print(f"API version:   {adapter.api_version}")
        except SalesforceAPIError as exc:
            _report(False, f"Salesforce authentication: {exc}", _AUTH_FIX)
            return 1
        _report(True, "Salesforce authentication")

        passed = True
        for check in (_check_leads, _check_lead_field, _check_task_field):
            try:
                passed = check(adapter) and passed
            except SalesforceAPIError as exc:
                passed = _report(False, f"{check.__name__}: {exc}")
    finally:
        adapter.close()
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
