"""Compare an executed reply action with the Gmail draft it created, read-only.

For the reply action row given in the local action database:
- the stored envelope passes the integrity check and is a reply draft, and the action
  has succeeded with a recorded Gmail draft ID;
- Gmail holds exactly one draft in the enquiry's thread under the action's key, with
  the recorded draft ID, so the draft was created once and is still unsent (a sent
  draft leaves the drafts list);
- that draft holds exactly the approved recipient, subject, In-Reply-To and text
  (leadops.integrations.gmail_drafts.matches, the comparison reconciliation uses).

Addresses and text are printed only with --show-values. The database is opened
read-only and the Gmail client is wrapped so that only the drafts list can be read.
Nothing is written or sent.
"""

import argparse
import sqlite3
import sys
from typing import Any, TextIO

from leadops.actions.authorization import AuthorizationError, load_verified_action
from leadops.actions.envelope import ReplyDraftAction
from leadops.integrations.gmail_drafts import DraftCopy, GmailUnavailable, matches, same_address

from live_opt_in import NOT_CONFIRMED_EXIT_CODE, live_run_confirmed


class ReadOnlyDrafts:
    """Passes on only the draft lookup the comparison needs."""

    def __init__(self, drafts: Any) -> None:
        self._drafts = drafts

    def drafts_with_key(self, thread_id: str, key: str) -> list[DraftCopy]:
        return self._drafts.drafts_with_key(thread_id, key)


def _check(label: str, ok: bool, out: TextIO) -> bool:
    print(f"  {label}: {'yes' if ok else 'NO'}", file=out)
    return ok


def check_reply(
    conn: sqlite3.Connection,
    gmail: ReadOnlyDrafts,
    row_id: int,
    show_values: bool = False,
    out: TextIO = sys.stdout,
) -> bool:
    try:
        action, envelope = load_verified_action(conn, row_id)
    except AuthorizationError as exc:
        print(f"Action {row_id}: FAIL ({exc.code})", file=out)
        return False
    if not isinstance(envelope, ReplyDraftAction):
        print(f"Action {row_id}: FAIL (a {action.kind} action, not a reply draft)", file=out)
        return False
    print(f"Action {row_id} ({action.kind}, version {action.version}):", file=out)
    if action.status != "succeeded" or not action.external_id:
        print(f"  FAIL: status is {action.status}, not succeeded with a draft ID", file=out)
        return False

    try:
        drafts = gmail.drafts_with_key(envelope.target.thread_id, envelope.target.key)
    except GmailUnavailable as exc:
        print(f"  FAIL: Gmail drafts could not be read ({exc})", file=out)
        return False
    ok = _check("exactly one draft under the action's key", len(drafts) == 1, out)
    if len(drafts) != 1:
        print(f"  found {len(drafts)}", file=out)
        print("  FAIL", file=out)
        return False
    draft = drafts[0]
    checks = [
        ("draft ID equals the recorded result", draft.draft_id == action.external_id),
        ("recipient is the approved one", same_address(draft.to, envelope.payload.to)),
        ("subject is the approved one", draft.subject == envelope.payload.subject),
        ("replies to the customer's message", draft.in_reply_to == envelope.target.in_reply_to),
        ("text and all fields match (production comparison)", matches(envelope, draft)),
    ]
    for label, passed in checks:
        ok = _check(label, passed, out) and ok
    if show_values:
        print(f"  to: approved {envelope.payload.to!r}, draft {draft.to!r}", file=out)
        print(f"  subject: {draft.subject!r}", file=out)
        print("  text:", file=out)
        for line in draft.body.splitlines():
            print(f"    {line}", file=out)
    print(f"  {'PASS' if ok else 'FAIL'}", file=out)
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("row", type=int, help="the reply action's row ID")
    parser.add_argument(
        "--show-values", action="store_true", help="print the recipient, subject and text"
    )
    args = parser.parse_args(argv)
    if not live_run_confirmed("the real Gmail test account (reading drafts only)"):
        return NOT_CONFIRMED_EXIT_CODE
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

    from leadops.actions import store
    from leadops.config import Settings, StoreSettings
    from leadops.integrations.gmail_drafts import MailDrafts

    path = StoreSettings().db_path
    if not path.exists():
        print(f"No action database at {path}", file=sys.stderr)
        return 1
    conn = store.open_readonly(path)
    try:
        ok = check_reply(conn, ReadOnlyDrafts(MailDrafts(Settings())), args.row, args.show_values)
    finally:
        conn.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
