"""Check the real Gmail connection by reading messages that match the lead query."""

import re
import sys

from googleapiclient.errors import HttpError

from leadops.config import Settings
from leadops.integrations.gmail_adapter import GmailAdapter, GmailAuthError

from live_opt_in import NOT_CONFIRMED_EXIT_CODE, live_run_confirmed

_MAX_MESSAGES = 5
_PREVIEW_LENGTH = 80
_EMAIL_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


def _printable(text: str) -> str:
    """Put text on one line with email addresses removed."""
    return _EMAIL_ADDRESS.sub("[email]", " ".join(text.split()))


def main() -> int:
    if not live_run_confirmed("the real Gmail test account"):
        return NOT_CONFIRMED_EXIT_CODE
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    settings = Settings()
    adapter = GmailAdapter(settings)
    try:
        message_ids = adapter.list_message_ids(settings.gmail_lead_query, _MAX_MESSAGES)
        print(f"PASS  Gmail authentication and message list ({len(message_ids)} messages)")
        if not message_ids:
            print(f"FAIL  No messages match the query: {settings.gmail_lead_query}")
            print("      Fix: add the query's label to a synthetic email in the test account.")
            return 1

        for message_id in message_ids:
            email = adapter.get_message(message_id)
            print(f"gmail_id:      {email.gmail_id}")
            print(f"sender domain: {email.from_address.rpartition('@')[2]}")
            print(f"subject:       {_printable(email.subject)}")
            print(f"body length:   {len(email.body_text)}")
            print(f"body start:    {_printable(email.body_text[:_PREVIEW_LENGTH])}")
    except GmailAuthError as exc:
        print(f"FAIL  {exc}")
        return 1
    except HttpError as exc:
        print(f"FAIL  Gmail API returned HTTP {exc.status_code}")
        return 1

    print(f"PASS  Read {len(message_ids)} messages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
