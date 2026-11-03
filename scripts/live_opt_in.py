"""Explicit opt-in for scripts that contact the real Gmail account or Salesforce org."""

import os
import sys

LIVE_ENV = "LEADOPS_LIVE"
NOT_CONFIRMED_EXIT_CODE = 2


def live_run_confirmed(services: str) -> bool:
    """Return True only when LEADOPS_LIVE=1; otherwise explain how to opt in."""
    if os.environ.get(LIVE_ENV) == "1":
        return True
    print(
        f"This script contacts {services}. It runs only when {LIVE_ENV}=1 is set.",
        file=sys.stderr,
    )
    return False
