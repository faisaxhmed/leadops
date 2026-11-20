"""Check duplicate matching against the real Salesforce org, read-only.

Starts the crm MCP server in read mode (write tools are not registered), confirms that
only read tools are offered, and runs duplicate lookups for synthetic enquiries
against the records created by hand for scripts/smoke_mcp.py: Account "Fjordline
Dental", and Leads at "Bryggen Consulting", "100% Clean" and "100X Clean". Only
search_crm is called. Nothing is written and no data is created.

Optional: --exact-email ADDRESS checks an exact_match for a synthetic address that
exactly one seeded Lead or Contact holds. The address is never printed.
"""

import argparse
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime

import anyio

from leadops.duplicates import (
    DuplicateAssessment,
    ToolSession,
    assess_duplicates,
    lookup_duplicates,
    plan_duplicate_searches,
)
from leadops.extraction import LeadDetails
from leadops.integrations.gmail_adapter import RawEmail
from leadops.mcp_client import open_session

from live_opt_in import NOT_CONFIRMED_EXIT_CODE, live_run_confirmed

READ_TOOLS = {"search_crm", "get_crm_record", "get_crm_activity"}


@dataclass(frozen=True)
class Case:
    label: str
    status: str
    reason: str
    company: str | None = None
    email: str | None = None
    # Record types of candidates that must carry the given evidence code.
    required: dict[str, str] = field(default_factory=dict)
    max_candidates: int | None = None


CASES = [
    Case(
        "company equal to a seeded Account",
        "possible_match",
        "domain_or_company_match",
        company="Fjordline Dental",
        required={"Account": "company_equal"},
    ),
    Case(
        "company equal to a seeded Lead",
        "possible_match",
        "domain_or_company_match",
        company="Bryggen Consulting",
        required={"Lead": "company_equal"},
    ),
    Case(
        "literal % matches only itself (100X Clean control stays out)",
        "possible_match",
        "domain_or_company_match",
        company="100% Clean",
        required={"Lead": "company_equal"},
        max_candidates=1,
    ),
    Case(
        "partial company match is weak evidence only",
        "no_match",
        "only_partial_company_matches",
        company="Fjordline",
        required={"Account": "company_partial"},
    ),
    Case(
        "unknown company",
        "no_match",
        "nothing_found",
        company="Qzxv Nonexistent Holdings",
        max_candidates=0,
    ),
    Case(
        "unknown email address and domain",
        "no_match",
        "nothing_found",
        email="duplicate-check@qzxv-nonexistent.no",
        max_candidates=0,
    ),
]


def raw_email() -> RawEmail:
    """A message with no usable sender, so only the case's own values are searched."""
    return RawEmail(
        gmail_id="smoke",
        thread_id="smoke",
        rfc_message_id=None,
        from_address="",
        subject="",
        received_at=datetime.now(UTC),
        body_text="",
    )


def problems(case: Case, result: DuplicateAssessment) -> list[str]:
    found = []
    if (result.status, result.reason) != (case.status, case.reason):
        found.append(f"expected {case.status}/{case.reason}, got {result.status}/{result.reason}")
    for record_type, evidence in case.required.items():
        if not any(
            c.record_type == record_type and evidence in c.evidence for c in result.candidates
        ):
            found.append(f"no {record_type} candidate with {evidence}")
    if case.max_candidates is not None and len(result.candidates) > case.max_candidates:
        found.append(f"expected at most {case.max_candidates} candidates")
    return found


def describe(result: DuplicateAssessment) -> str:
    """Status, codes and record IDs only; no names or addresses."""
    candidates = "; ".join(
        f"{c.record_type} {c.record_id} [{', '.join(c.evidence)}] company={c.company}"
        for c in result.candidates
    )
    extra = []
    if result.truncated:
        extra.append(f"truncated={list(result.truncated)}")
    if result.failed:
        extra.append(f"failed={list(result.failed)}")
    return f"{result.status}/{result.reason} searched={list(result.searched)} " + (
        f"candidates: {candidates or 'none'} {' '.join(extra)}"
    )


async def run_case(session: ToolSession, case: Case) -> bool:
    plan = plan_duplicate_searches(
        LeadDetails(email=case.email, company_name=case.company), raw_email()
    )
    result = assess_duplicates(plan, await lookup_duplicates(session, plan))
    found = problems(case, result)
    print(f"{'FAIL' if found else 'PASS'}  {case.label}")
    print(f"      {describe(result)}")
    for problem in found:
        print(f"      {problem}")
    return not found


async def run_exact(session: ToolSession, address: str) -> bool:
    plan = plan_duplicate_searches(LeadDetails(email=address), raw_email())
    result = assess_duplicates(plan, await lookup_duplicates(session, plan))
    passed = result.status == "exact_match" and result.primary_record_id is not None
    print(f"{'PASS' if passed else 'FAIL'}  exact_match for the given address (not printed)")
    print(f"      {describe(result)}")
    return passed


async def run(exact_email: str | None) -> int:
    passed = True
    async with open_session("crm", "read") as session:
        tools = {tool.name for tool in (await session.list_tools()).tools}
        if tools != READ_TOOLS:
            print(f"FAIL  crm server in read mode offers {sorted(tools)}; stopping")
            return 1
        print("PASS  crm server in read mode offers read tools only")
        for case in CASES:
            passed = await run_case(session, case) and passed
        if exact_email:
            passed = await run_exact(session, exact_email) and passed
        else:
            print("SKIP  exact_match (no --exact-email given)")
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--exact-email", help="synthetic address held by one seeded record")
    args = parser.parse_args(argv)
    if not live_run_confirmed("the real Salesforce org (read-only searches)"):
        return NOT_CONFIRMED_EXIT_CODE
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    return anyio.run(run, args.exact_email)


if __name__ == "__main__":
    sys.exit(main())
