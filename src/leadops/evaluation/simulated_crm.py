"""A read-only CRM session that answers search_crm from a case's simulated records.

It follows the documented search semantics of the real tool, so the unchanged
duplicate lookup runs against it:
- the arguments are validated with parse_search_criteria, as the server does;
- email: Leads and Contacts whose email equals the address, ignoring case (Salesforce
  compares Email without regard to case), in either domain form;
- email_domain: Leads and Contacts whose email ends with "@" and the domain;
- company: Leads whose company and Accounts whose name contain the value, ignoring
  case (a contains-match, as SOQL LIKE '%value%');
- one result list per object, Leads first, cut at SEARCH_LIMIT records each;
- projected matches only (no email addresses, names or free text), with the criterion
  that found them.

A search kind listed in failing_searches returns a tool error. The two email searches
both use the email criterion; the sender search is told apart by its address.
"""

from collections.abc import Iterable

from mcp.types import CallToolResult, TextContent

from leadops.crm.projection import SearchMatch
from leadops.crm.search import SEARCH_LIMIT, SearchValidationError, parse_search_criteria
from leadops.email_address import InvalidEmailError, parse_domain, parse_email
from leadops.evaluation.dataset import CrmRecord, SimulatedCrm

_OBJECTS = {
    "email": ("Lead", "Contact"),
    "email_domain": ("Lead", "Contact"),
    "company": ("Lead", "Account"),
}


class SimulatedCrmSession:
    """Answers search_crm calls; records every call for inspection."""

    def __init__(self, crm: SimulatedCrm, sender_address: str) -> None:
        self.crm = crm
        self.calls: list[tuple[str, dict[str, object]]] = []
        self._sender = _identity(sender_address)

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        self.calls.append((name, dict(arguments)))
        if name != "search_crm":
            return _error(f"Unknown tool {name}")
        if self._kind(arguments) in self.crm.failing_searches:
            return _error("CRM search failed")
        try:
            criteria = parse_search_criteria(**{k: v for k, v in arguments.items()})  # type: ignore[arg-type]
        except (SearchValidationError, ValueError, TypeError):
            return _error("Invalid search criteria")
        matches: dict[str, SearchMatch] = {}
        for criterion in ("email", "email_domain", "company"):
            value = getattr(criteria, criterion)
            if value:
                for match in self.search(criterion, value):
                    matches.setdefault(match.record_id, match)
        result = [match.model_dump(mode="json") for match in matches.values()]
        return CallToolResult(content=[], structuredContent={"result": result})

    def search(self, criterion: str, value: str) -> list[SearchMatch]:
        found: list[SearchMatch] = []
        for sobject in _OBJECTS[criterion]:
            hits = [r for r in self._of_type(sobject) if self._matches(r, criterion, value)]
            found += [self._project(record, criterion) for record in hits[:SEARCH_LIMIT]]
        return found

    def exact_email(self, address: str) -> list[str]:
        """Record IDs whose email equals the address, ignoring case: the exact
        sender-email baseline. An unparseable address finds nothing."""
        try:
            parse_email(address.strip())
        except InvalidEmailError:
            return []
        return [match.record_id for match in self.search("email", address.strip())]

    def _kind(self, arguments: dict[str, object]) -> str:
        if "email" in arguments:
            return (
                "sender_email"
                if _identity(str(arguments["email"])) == self._sender
                else ("extracted_email")
            )
        if "email_domain" in arguments:
            return "email_domain"
        return "company"

    def _of_type(self, sobject: str) -> Iterable[CrmRecord]:
        return (record for record in self.crm.records if record.record_type == sobject)

    def _matches(self, record: CrmRecord, criterion: str, value: str) -> bool:
        if criterion == "company":
            company = record.company or ""
            return value.casefold() in company.casefold()
        if record.email is None:
            return False
        email = record.email.strip()
        if criterion == "email":
            return _same_address(email, value)
        domain = parse_domain(value)
        stored = email.rsplit("@", 1)[-1].casefold()
        return stored in (domain.domain.casefold(), domain.ascii_domain.casefold())

    def _project(self, record: CrmRecord, criterion: str) -> SearchMatch:
        return SearchMatch(
            record_id=record.record_id,
            record_type=record.record_type,
            account_id=record.account_id,
            company_name=self.crm.company_of(record),
            status=record.status,
            last_activity_date=record.last_activity_date,
            matched_criteria=[criterion],  # type: ignore[list-item]
        )


def _same_address(stored: str, searched: str) -> bool:
    try:
        left, right = parse_email(stored), parse_email(searched)
    except InvalidEmailError:
        return False
    # Case-insensitive like Salesforce; either domain form matches.
    return (
        left.local_part.casefold() == right.local_part.casefold()
        and left.ascii_domain.casefold() == right.ascii_domain.casefold()
    )


def _identity(address: str) -> str | None:
    try:
        return parse_email(address.strip()).identity
    except InvalidEmailError:
        return None


def _error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)
