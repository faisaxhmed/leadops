"""Check that Salesforce rejects a second Lead and Task with an existing LeadOps key.

This is a deliberate test outside the normal execution path: it calls the adapter's
create directly, without an approval or the execution gate, because the gate stops
before sending when a key already exists. It therefore runs only with LEADOPS_LIVE=1
and --confirm-duplicate-attempt, and only re-sends payloads that were already
approved and executed, with their existing keys:

1. Read-only pre-checks (any failure stops before a write is attempted): the Lead and
   Task actions are stored intact, of the right kinds, succeeded with record IDs; both
   key fields describe as unique External IDs; each key finds exactly the recorded
   record.
2. One create of the Lead with its stored fields and key, allowSave=false. Expected:
   DUPLICATE_VALUE (proves the unique key) or DUPLICATES_DETECTED (the duplicate rule
   rejected it first: nothing written, but the unique key is not proven).
3. Only if the Lead was rejected that way: one create of the Task with its stored
   fields, key and WhoId. Expected: DUPLICATE_VALUE.
4. Read-only post-checks: each key still finds exactly the original record.

Anything else stops at once: an accepted create prints the new record ID (to be
deleted by hand; LeadOps has no delete), an uncertain response asks for a manual check.
Nothing is retried and nothing is written to the local database. Only codes and record
IDs are printed.
"""

import argparse
import sqlite3
import sys
from typing import Any, TextIO

from leadops.actions import store
from leadops.actions.authorization import AuthorizationError, load_verified_action
from leadops.actions.gate import SOBJECTS, expected_fields
from leadops.integrations.salesforce_adapter import (
    SalesforceAPIError,
    SalesforceWriteFailed,
    SalesforceWriteUncertain,
)

from live_opt_in import NOT_CONFIRMED_EXIT_CODE, live_run_confirmed

CONFIRM_FLAG = "--confirm-duplicate-attempt"
KINDS = {"lead": "crm.create_lead", "task": "crm.create_followup_task"}


class Stop(Exception):
    """A check failed; the message says what to do."""


def prepare(conn: sqlite3.Connection, crm: Any, row_id: int, role: str) -> tuple[Any, dict]:
    """Read-only checks for one action; returns the action and the fields to re-send."""
    try:
        action, envelope = load_verified_action(conn, row_id)
    except AuthorizationError as exc:
        raise Stop(f"{role} action {row_id}: {exc.code}") from None
    if action.kind != KINDS[role]:
        raise Stop(f"{role} action {row_id} is {action.kind}, not {KINDS[role]}")
    if action.status != "succeeded" or not action.external_id:
        raise Stop(f"{role} action {row_id} has status {action.status}, not succeeded")
    sobject = SOBJECTS[action.kind]
    if not crm.key_field_status(sobject).enforces_uniqueness:
        raise Stop(f"{sobject} key field is not a unique External ID")
    records = crm.find_by_key(sobject, envelope.target.key)
    if [record.get("Id") for record in records] != [action.external_id]:
        raise Stop(
            f"{sobject} key does not find exactly the recorded record ({len(records)} found)"
        )
    return action, expected_fields(crm, envelope)


def attempt(crm: Any, action: Any, fields: dict, out: TextIO) -> str:
    """One create with an existing key. Returns the outcome code; raises Stop on danger."""
    sobject = SOBJECTS[action.kind]
    try:
        record_id = crm.create_record(sobject, fields, allow_duplicate_save=False)
    except SalesforceWriteFailed as exc:
        print(f"{sobject}: rejected with {exc.error_code} (HTTP {exc.status_code})", file=out)
        return exc.error_code
    except SalesforceWriteUncertain as exc:
        raise Stop(
            f"{sobject}: outcome unknown ({exc.error_code}). Check Salesforce by hand for a "
            f"second {sobject} with key {fields[_key_field(sobject)]}"
        ) from None
    raise Stop(
        f"{sobject}: ACCEPTED as {record_id}. The unique key did not hold. Delete record "
        f"{record_id} by hand in Salesforce"
    )


def _key_field(sobject: str) -> str:
    return "LeadOps_Key__c" if sobject == "Lead" else "LeadOps_Action_Key__c"


def post_check(crm: Any, action: Any, fields: dict) -> bool:
    sobject = SOBJECTS[action.kind]
    records = crm.find_by_key(sobject, fields[_key_field(sobject)])
    return [record.get("Id") for record in records] == [action.external_id]


def run(conn: sqlite3.Connection, crm: Any, lead_row: int, task_row: int, out: TextIO) -> int:
    try:
        lead, lead_fields = prepare(conn, crm, lead_row, "lead")
        task, task_fields = prepare(conn, crm, task_row, "task")
        print(
            f"Pre-checks passed: Lead {lead.external_id} (action {lead_row}), "
            f"Task {task.external_id} (action {task_row})",
            file=out,
        )
        lead_code = attempt(crm, lead, lead_fields, out)
        if lead_code not in ("DUPLICATE_VALUE", "DUPLICATES_DETECTED"):
            raise Stop(f"Lead: unexpected rejection {lead_code}; the Task attempt is skipped")
        task_code = attempt(crm, task, task_fields, out)
        intact = post_check(crm, lead, lead_fields) and post_check(crm, task, task_fields)
    except Stop as stop:
        print(f"STOPPED: {stop}", file=out)
        return 1
    except SalesforceAPIError as exc:
        print(f"STOPPED: Salesforce lookup failed ({exc.error_code})", file=out)
        return 1

    print(
        f"Post-checks: {'each key still finds only the original record' if intact else 'FAILED'}",
        file=out,
    )
    lead_proven = lead_code == "DUPLICATE_VALUE"
    task_proven = task_code == "DUPLICATE_VALUE"
    print(
        "Lead unique key enforcement: "
        + (
            "proven (DUPLICATE_VALUE)"
            if lead_proven
            else "NOT proven: the duplicate rule rejected it first (DUPLICATES_DETECTED); "
            "nothing was written"
        ),
        file=out,
    )
    print(
        "Task unique key enforcement: "
        + ("proven (DUPLICATE_VALUE)" if task_proven else f"NOT proven ({task_code})"),
        file=out,
    )
    passed = intact and task_proven
    print("PASS" if passed else "FAIL", file=out)
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lead-row", type=int, required=True)
    parser.add_argument("--task-row", type=int, required=True)
    parser.add_argument(CONFIRM_FLAG, dest="confirmed", action="store_true")
    args = parser.parse_args(argv)
    if not live_run_confirmed("the real Salesforce org and attempts two duplicate creates"):
        return NOT_CONFIRMED_EXIT_CODE
    if not args.confirmed:
        print(f"Add {CONFIRM_FLAG} to attempt the duplicate creates.", file=sys.stderr)
        return NOT_CONFIRMED_EXIT_CODE

    from leadops.config import Settings, StoreSettings
    from leadops.integrations.salesforce_adapter import SalesforceAdapter

    path = StoreSettings().db_path
    if not path.exists():
        print(f"No action database at {path}", file=sys.stderr)
        return 1
    conn = store.open_readonly(path)
    adapter = SalesforceAdapter(Settings())
    try:
        return run(conn, adapter, args.lead_row, args.task_row, sys.stdout)
    finally:
        adapter.close()
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
