"""Compare executed CRM actions with their Salesforce records, read-only.

For each action row given (default 1 and 2) in the local action database:
- the stored envelope passes the integrity check, and the action has succeeded with a
  recorded Salesforce record ID;
- the production comparison (leadops.actions.gate.compare_with_salesforce) finds
  exactly one record under the action's key, with the recorded ID, and reports match;
- a Task that depends on a Lead action points to that Lead's record (WhoId).

For every field it also reports whether Salesforce holds the approved value exactly
(equal), the same email address in another form, such as a Unicode domain stored in
its xn-- form (equivalent; accepted by the production comparison), a value that
differs only by letter case or surrounding whitespace (normalized; not accepted), or
a different value. Values are printed only with --show-values.

The database is opened read-only, and the Salesforce client is wrapped so that only
SOQL queries can be sent. Nothing is written anywhere.
"""

import argparse
import sqlite3
import sys
from collections.abc import Sequence
from typing import Any, TextIO

from leadops.actions import store
from leadops.actions.authorization import AuthorizationError, load_verified_action
from leadops.actions.envelope import LeadAction
from leadops.actions.gate import (
    SOBJECTS,
    compare_with_salesforce,
    expected_fields,
    field_matches,
)

from live_opt_in import NOT_CONFIRMED_EXIT_CODE, live_run_confirmed

DEFAULT_ROWS = (1, 2)
ACCEPTED = ("equal", "equivalent")


class ReadOnlyCrm:
    """Passes on only the read calls the comparison needs."""

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    def query(self, soql: str) -> list[dict[str, Any]]:
        return self._adapter.query(soql)

    def find_by_key(self, sobject: str, key: str) -> list[dict[str, Any]]:
        return self._adapter.find_by_key(sobject, key)


def classify(name: str, expected: str | None, actual: Any) -> str:
    if actual == expected:
        return "equal"
    if expected is not None and field_matches(name, expected, actual):
        return "equivalent"
    if (
        isinstance(expected, str)
        and isinstance(actual, str)
        and actual.strip().casefold() == expected.strip().casefold()
    ):
        return "normalized"
    return "different"


def check_action(
    conn: sqlite3.Connection, crm: ReadOnlyCrm, row_id: int, show_values: bool, out: TextIO
) -> bool:
    try:
        action, envelope = load_verified_action(conn, row_id)
    except AuthorizationError as exc:
        print(f"Action {row_id}: FAIL ({exc.code})", file=out)
        return False
    sobject = SOBJECTS[action.kind]
    print(f"Action {row_id} ({action.kind}, {sobject} {action.external_id}):", file=out)
    if action.status != "succeeded" or not action.external_id:
        print(f"  FAIL: status is {action.status}, not succeeded with a record ID", file=out)
        return False

    try:
        verdict = compare_with_salesforce(crm, envelope)  # type: ignore[arg-type]
        records = crm.find_by_key(sobject, envelope.target.key)
        expected = expected_fields(crm, envelope)  # type: ignore[arg-type]
    except Exception as exc:
        print(f"  FAIL: Salesforce lookup failed ({type(exc).__name__})", file=out)
        return False
    print(f"  production comparison: {verdict.status}", file=out)
    ok = verdict.status == "match"

    same_id = verdict.record_id == action.external_id
    print(f"  record ID equals the recorded result: {'yes' if same_id else 'NO'}", file=out)
    ok = ok and same_id

    if len(records) == 1:
        record = records[0]
        if isinstance(envelope, LeadAction) and envelope.payload.first_name is None:
            expected = {**expected, "FirstName": None}  # type: ignore[dict-item]
        for name, value in expected.items():
            outcome = classify(name, value, record.get(name))
            line = f"  {name}: {outcome}"
            if show_values and outcome != "equal":
                line += f" (approved {value!r}, Salesforce {record.get(name)!r})"
            print(line, file=out)
            ok = ok and outcome in ACCEPTED

    if action.depends_on is not None:
        lead = store.get_action(conn, action.depends_on)
        who = records[0].get("WhoId") if len(records) == 1 else None
        linked = lead.status == "succeeded" and who == lead.external_id
        print(
            f"  WhoId is the Lead of action {lead.row_id} ({lead.external_id}): "
            f"{'yes' if linked else 'NO'}",
            file=out,
        )
        ok = ok and linked
    print(f"  {'PASS' if ok else 'FAIL'}", file=out)
    return ok


def run(
    conn: sqlite3.Connection,
    crm: ReadOnlyCrm,
    rows: Sequence[int],
    show_values: bool = False,
    out: TextIO = sys.stdout,
) -> int:
    results = [check_action(conn, crm, row_id, show_values, out) for row_id in rows]
    print(f"{sum(results)} of {len(results)} actions match Salesforce", file=out)
    return 0 if all(results) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("rows", nargs="*", type=int, default=list(DEFAULT_ROWS))
    parser.add_argument(
        "--show-values", action="store_true", help="print approved and stored values that differ"
    )
    args = parser.parse_args(argv)
    if not live_run_confirmed("the real Salesforce org (read-only queries)"):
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
        return run(conn, ReadOnlyCrm(adapter), args.rows, args.show_values)
    finally:
        adapter.close()
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
