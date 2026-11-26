"""Deterministic duplicate matching against existing CRM records.

Three steps:
1. plan_duplicate_searches (pure): which search_crm calls to make, one per
   identifier, and which identifiers were skipped and why.
2. lookup_duplicates (async): runs the plan through the read-only search_crm tool.
3. assess_duplicates (pure): turns the results into a DuplicateAssessment.

Nothing here creates, updates or merges a CRM record, and nothing picks a record when
the evidence is ambiguous. The assessment is evidence for the human reviewer. Every
status, exact_match included, is a lookup result and never permission to change a
record: any CRM write still needs human approval of its exact payload and a fresh
duplicate lookup immediately before it runs.

Status precedence, first match wins:
1. lookup_failed: a planned search failed. Results of the other searches are kept.
2. ambiguous: the email searches together found more than one record (a Lead and a
   Contact count as two), or an email search was cut off at the search limit, or
   exactly one record was found by email but its CRM company clearly differs from the
   extracted company.
3. exact_match: exactly one record found by an exact email search and no conflict.
   This means only that the CRM holds a record with that address (Salesforce compares
   email case-insensitively); it is not a verified identity.
4. incomplete_search: no email match, and a search was cut off or nothing could be
   searched. Never reported as a possible match or no match.
5. possible_match: a record whose email domain matched, or whose company name is
   equal to the extracted one after normalization.
6. no_match: nothing beyond partial company matches, which stay visible as weak
   evidence. Skipped searches are listed, so gaps such as a missing company are seen.

An assessment holds record IDs, record types, codes and search kinds only: no email
addresses, no extracted text and no CRM names.
"""

from collections.abc import Iterable
from typing import Annotated, Literal, Protocol, Self

import anyio
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from leadops.business_profile import contains_phrase, normalize_text
from leadops.crm.projection import RecordType, SearchMatch
from leadops.crm.search import FREE_DOMAINS, SEARCH_LIMIT
from leadops.email_address import EmailAddress, InvalidEmailError, parse_email
from leadops.extraction import LeadDetails
from leadops.integrations.gmail_adapter import RawEmail
from leadops.qualification import message_signals

SearchKind = Literal["extracted_email", "sender_email", "email_domain", "company"]
SkipReason = Literal[
    "no_valid_email",
    "sender_unusable",
    "same_as_extracted",
    "free_mail_domain",
    "same_domain",
    "company_missing",
    "company_too_short",
]
Evidence = Literal[
    "email_extracted",
    "email_sender",
    "email_domain",
    "company_equal",
    "company_partial",
    "account_of_email_match",
]
CompanyComparison = Literal["equal", "partial", "different", "unknown"]
DuplicateStatus = Literal[
    "lookup_failed",
    "ambiguous",
    "exact_match",
    "incomplete_search",
    "possible_match",
    "no_match",
]
DuplicateReason = Literal[
    "search_failed",
    "multiple_email_matches",
    "email_search_truncated",
    "email_match_company_conflict",
    "unique_email_match",
    "search_truncated",
    "nothing_searchable",
    "domain_or_company_match",
    "only_partial_company_matches",
    "nothing_found",
]

STATUS_FOR_REASON: dict[str, DuplicateStatus] = {
    "search_failed": "lookup_failed",
    "multiple_email_matches": "ambiguous",
    "email_search_truncated": "ambiguous",
    "email_match_company_conflict": "ambiguous",
    "unique_email_match": "exact_match",
    "search_truncated": "incomplete_search",
    "nothing_searchable": "incomplete_search",
    "domain_or_company_match": "possible_match",
    "only_partial_company_matches": "no_match",
    "nothing_found": "no_match",
}

MIN_COMPANY_LENGTH = 2
_EMAIL_EVIDENCE: dict[SearchKind, Evidence] = {
    "extracted_email": "email_extracted",
    "sender_email": "email_sender",
}
_EVIDENCE_ORDER: tuple[Evidence, ...] = (
    "email_extracted",
    "email_sender",
    "email_domain",
    "company_equal",
    "company_partial",
    "account_of_email_match",
)
# Legal-form words removed from the end of a company name before comparing.
_LEGAL_FORMS = frozenset(
    {
        "as", "asa", "ab", "oy", "aps", "ans", "da", "ltd", "limited", "plc", "inc",
        "incorporated", "llc", "corp", "corporation", "co", "company", "gmbh", "sa",
        "bv", "nv",
    }
)  # fmt: skip


class PlannedSearch(BaseModel):
    """One search_crm call. arguments holds the searched value (an address, a domain
    or a company name), so a plan is kept in memory and never logged."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: SearchKind
    arguments: dict[str, str]


class SkippedSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: SearchKind
    reason: SkipReason


class SearchPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    searches: tuple[PlannedSearch, ...] = ()
    skipped: tuple[SkippedSearch, ...] = ()
    # The extracted company, compared with CRM company names; never sent anywhere else.
    company: str | None = None


class SearchOutcome(BaseModel):
    """The result of one planned search: its matches, or failed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: SearchKind
    failed: bool = False
    matches: tuple[SearchMatch, ...] = ()

    @model_validator(mode="after")
    def check_failed(self) -> Self:
        if self.failed and self.matches:
            raise ValueError("a failed search has no matches")
        return self

    @property
    def truncated(self) -> bool:
        """True when some record type reached the search limit, so more may exist."""
        counts: dict[str, int] = {}
        for match in self.matches:
            counts[match.record_type] = counts.get(match.record_type, 0) + 1
        return any(count >= SEARCH_LIMIT for count in counts.values())


class Candidate(BaseModel):
    """A CRM record found by at least one search, with the evidence for it.

    company is the comparison of the CRM company name with the extracted one: unknown
    when either is missing.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    record_id: Annotated[str, Field(min_length=1)]
    record_type: RecordType
    account_id: str | None = None
    evidence: Annotated[tuple[Evidence, ...], Field(min_length=1)]
    company: CompanyComparison

    @property
    def email_evidence(self) -> bool:
        return any(item in ("email_extracted", "email_sender") for item in self.evidence)


class DuplicateAssessment(BaseModel):
    """The result of one duplicate lookup. primary_record_id names the record an
    exact_match points to; it is not permission to update that record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: DuplicateStatus
    reason: DuplicateReason
    # The single record for exact_match only; never set for ambiguous results.
    primary_record_id: str | None = None
    candidates: tuple[Candidate, ...] = ()
    searched: tuple[SearchKind, ...] = ()
    skipped: tuple[SkippedSearch, ...] = ()
    truncated: tuple[SearchKind, ...] = ()
    failed: tuple[SearchKind, ...] = ()

    @model_validator(mode="after")
    def check_consistency(self) -> Self:
        if self.status != STATUS_FOR_REASON[self.reason]:
            raise ValueError(f"reason {self.reason} does not fit status {self.status}")
        ids = [candidate.record_id for candidate in self.candidates]
        if len(set(ids)) != len(ids):
            raise ValueError("a record is listed more than once")
        if bool(self.failed) != (self.status == "lookup_failed"):
            raise ValueError("lookup_failed exactly when a search failed")
        if not set(self.failed) <= set(self.searched):
            raise ValueError("only searched kinds can fail")
        if not set(self.truncated) <= set(self.searched):
            raise ValueError("only searched kinds can be truncated")
        if self.truncated and self.status in ("possible_match", "no_match"):
            raise ValueError("a truncated search never gives possible_match or no_match")
        if (self.reason == "nothing_searchable") != (not self.searched):
            raise ValueError("nothing_searchable exactly when no search ran")

        email_matches = [c for c in self.candidates if c.email_evidence]
        if (self.primary_record_id is not None) != (self.status == "exact_match"):
            raise ValueError("primary_record_id is set for exact_match only")
        if self.status == "exact_match" and (
            len(email_matches) != 1
            or email_matches[0].record_id != self.primary_record_id
            or email_matches[0].company == "different"
        ):
            raise ValueError("exact_match needs one email-matched record without conflict")
        if self.reason == "multiple_email_matches" and len(email_matches) < 2:
            raise ValueError("multiple_email_matches needs at least two email-matched records")
        if self.status == "possible_match" and not any(
            item in ("email_domain", "company_equal")
            for candidate in self.candidates
            for item in candidate.evidence
        ):
            raise ValueError("possible_match needs domain or equal-company evidence")
        return self


# --- Planning ----------------------------------------------------------------------


def plan_duplicate_searches(details: LeadDetails, email: RawEmail) -> SearchPlan:
    """Searches in order: extracted email, sender email, email domains, company.

    Email domains are taken from every usable address the message carries (the valid
    extracted email and the usable Gmail sender), whether or not that address's own
    email search runs. When the sender has the same identity as the extracted email,
    its email search is skipped (same_as_extracted) but it still counts as an address,
    so its domain, which repeats the extracted email's domain, is recorded as a second
    skipped search (email_domain, same_domain). The searches that run are the same
    either way; the skip only makes every address visible in the plan.
    """
    searches: list[PlannedSearch] = []
    skipped: list[SkippedSearch] = []

    extracted = _parsed(details.email)
    if extracted is not None:
        searches.append(_search("extracted_email", email=extracted.normalized))
    else:
        skipped.append(SkippedSearch(kind="extracted_email", reason="no_valid_email"))

    sender = _parsed(email.from_address.strip())
    if sender is None or message_signals(email).sender_status != "valid":
        sender = None
        skipped.append(SkippedSearch(kind="sender_email", reason="sender_unusable"))
    elif extracted is not None and sender.identity == extracted.identity:
        skipped.append(SkippedSearch(kind="sender_email", reason="same_as_extracted"))
    else:
        searches.append(_search("sender_email", email=sender.normalized))

    addresses = [address for address in (extracted, sender) if address is not None]
    if not addresses:
        skipped.append(SkippedSearch(kind="email_domain", reason="no_valid_email"))
    seen_domains: set[str] = set()
    for address in addresses:
        if address.ascii_domain in FREE_DOMAINS:
            skipped.append(SkippedSearch(kind="email_domain", reason="free_mail_domain"))
        elif address.ascii_domain in seen_domains:
            skipped.append(SkippedSearch(kind="email_domain", reason="same_domain"))
        else:
            seen_domains.add(address.ascii_domain)
            searches.append(_search("email_domain", email_domain=address.domain))

    company = details.company_name
    if company is None:
        skipped.append(SkippedSearch(kind="company", reason="company_missing"))
    elif len(company) < MIN_COMPANY_LENGTH:
        skipped.append(SkippedSearch(kind="company", reason="company_too_short"))
    else:
        searches.append(_search("company", company=company))

    return SearchPlan(searches=tuple(searches), skipped=tuple(skipped), company=company)


def _parsed(value: str | None) -> EmailAddress | None:
    if not value:
        return None
    try:
        return parse_email(value)
    except InvalidEmailError:
        return None


def _search(kind: SearchKind, **arguments: str) -> PlannedSearch:
    return PlannedSearch(kind=kind, arguments=arguments)


# --- Lookup ------------------------------------------------------------------------


class ToolSession(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult: ...


# Known failures of the MCP session or its transport: a protocol error or timeout
# reported by the server (McpError), a closed or broken stdio stream, or an operating
# system or timeout error. Any other exception is a programming error and propagates.
LOOKUP_FAILURES: tuple[type[BaseException], ...] = (
    McpError,
    anyio.ClosedResourceError,
    anyio.BrokenResourceError,
    anyio.EndOfStream,
    OSError,
    TimeoutError,
)


async def lookup_duplicates(session: ToolSession, plan: SearchPlan) -> tuple[SearchOutcome, ...]:
    """Run each planned search through search_crm in a read-mode crm session.

    A tool error, a known session or transport failure (LOOKUP_FAILURES) or a
    malformed result marks that search failed; the other searches still run.
    """
    outcomes: list[SearchOutcome] = []
    for search in plan.searches:
        try:
            result = await session.call_tool("search_crm", dict(search.arguments))
        except LOOKUP_FAILURES:
            outcomes.append(SearchOutcome(kind=search.kind, failed=True))
            continue
        matches = None if result.isError else _matches(result)
        if matches is None:
            outcomes.append(SearchOutcome(kind=search.kind, failed=True))
        else:
            outcomes.append(SearchOutcome(kind=search.kind, matches=matches))
    return tuple(outcomes)


def _matches(result: CallToolResult) -> tuple[SearchMatch, ...] | None:
    content = result.structuredContent
    if not isinstance(content, dict) or not isinstance(content.get("result"), list):
        return None
    try:
        return tuple(SearchMatch.model_validate(item) for item in content["result"])
    except ValidationError:
        return None


# --- Assessment --------------------------------------------------------------------


def company_key(name: str | None) -> str:
    """Normalized company name without legal-form words at the end ("Nordvik
    Logistics AS" -> "nordvik logistics"). A name made only of such words is kept."""
    if name is None:
        return ""
    words = normalize_text(name).split()
    end = len(words)
    while end > 1 and words[end - 1] in _LEGAL_FORMS:
        end -= 1
    return " ".join(words[:end])


def compare_companies(extracted: str | None, crm: str | None) -> CompanyComparison:
    left, right = company_key(extracted), company_key(crm)
    if not left or not right:
        return "unknown"
    if left == right:
        return "equal"
    if contains_phrase(left, right) or contains_phrase(right, left):
        return "partial"
    return "different"


def assess_duplicates(plan: SearchPlan, outcomes: tuple[SearchOutcome, ...]) -> DuplicateAssessment:
    if [outcome.kind for outcome in outcomes] != [search.kind for search in plan.searches]:
        raise ValueError("outcomes must match the planned searches one to one, in order")

    candidates = _candidates(plan.company, outcomes)
    searched = _unique(outcome.kind for outcome in outcomes)
    failed = _unique(outcome.kind for outcome in outcomes if outcome.failed)
    truncated = _unique(outcome.kind for outcome in outcomes if outcome.truncated)
    email_matches = [c for c in candidates if c.email_evidence]
    email_truncated = any(kind in _EMAIL_EVIDENCE for kind in truncated)

    primary = None
    if failed:
        reason: DuplicateReason = "search_failed"
    elif email_truncated:
        reason = "email_search_truncated"
    elif len(email_matches) > 1:
        reason = "multiple_email_matches"
    elif email_matches and email_matches[0].company == "different":
        reason = "email_match_company_conflict"
    elif email_matches:
        reason, primary = "unique_email_match", email_matches[0].record_id
    elif not searched:
        reason = "nothing_searchable"
    elif truncated:
        reason = "search_truncated"
    elif any(_is_possible(candidate) for candidate in candidates):
        reason = "domain_or_company_match"
    elif candidates:
        reason = "only_partial_company_matches"
    else:
        reason = "nothing_found"

    return DuplicateAssessment(
        status=STATUS_FOR_REASON[reason],
        reason=reason,
        primary_record_id=primary,
        candidates=candidates,
        searched=searched,
        skipped=plan.skipped,
        truncated=truncated,
        failed=failed,
    )


def _is_possible(candidate: Candidate) -> bool:
    return any(item in ("email_domain", "company_equal") for item in candidate.evidence)


def _candidates(company: str | None, outcomes: tuple[SearchOutcome, ...]) -> tuple[Candidate, ...]:
    """One candidate per record, in the order first found, with all its evidence."""
    found: dict[str, SearchMatch] = {}
    evidence: dict[str, set[Evidence]] = {}
    for outcome in outcomes:
        for match in outcome.matches:
            found.setdefault(match.record_id, match)
            items = evidence.setdefault(match.record_id, set())
            if outcome.kind in _EMAIL_EVIDENCE:
                items.add(_EMAIL_EVIDENCE[outcome.kind])
            elif outcome.kind == "email_domain":
                items.add("email_domain")
            elif compare_companies(company, match.company_name) == "equal":
                items.add("company_equal")
            else:
                # The search is a contains-match, so anything not equal is partial.
                items.add("company_partial")

    # A Contact found by email links to its Account; an Account found by company
    # with that ID supports the email match instead of being a separate company.
    email_found = [
        record_id
        for record_id, items in evidence.items()
        if "email_extracted" in items or "email_sender" in items
    ]
    if len(email_found) == 1:
        account_id = found[email_found[0]].account_id
        if account_id is not None and account_id in evidence:
            evidence[account_id].add("account_of_email_match")

    return tuple(
        Candidate(
            record_id=record_id,
            record_type=match.record_type,
            account_id=match.account_id,
            evidence=tuple(item for item in _EVIDENCE_ORDER if item in evidence[record_id]),
            company=compare_companies(company, match.company_name),
        )
        for record_id, match in found.items()
    )


def _unique(kinds: Iterable[SearchKind]) -> tuple[SearchKind, ...]:
    return tuple(dict.fromkeys(kinds))
