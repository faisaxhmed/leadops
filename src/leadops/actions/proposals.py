"""Deterministic CRM action proposals from a processed enquiry.

build_proposals reads an EnquiryResult (and the email it came from) and returns at
most one Lead and one Task proposal, each with the reason when it was not proposed.
It makes no model call and no CRM call: Claude never chooses or runs a write. Storing
the proposals (store_proposals) creates rows in status proposed; nothing is approved,
executed or retried here.

Lead: only for a qualified enquiry whose extraction succeeded, whose duplicate lookup
ran completely and found nothing (status no_match, reason nothing_found, no
candidates, nothing truncated or failed), and which has a company, a contact name and
an email address the customer stated (the extracted email). Splitting the contact
name into first and last name is a suggestion: the envelope always carries the review
flag name_split_suggested.

Task: only when the recommendations include consider_followup_task, and then for
- a newly proposed Lead (the task refers to its key and depends on its action), or
- an exact_match whose primary record is a Lead or Contact, with every candidate
  listed in the basis so execution can check nothing changed.
An ambiguous, possible, incomplete, failed or missing lookup never gives a proposal.

The basis searches are rebuilt with plan_duplicate_searches from the same details and
email; the rebuilt search kinds must equal the searches the lookup ran, and every
value must pass the CRM search validator (parse_search_criteria), so execution can
re-run exactly those searches.

Action IDs are derived from the Gmail ID and the action kind, so building twice gives
the same envelopes and storing twice creates nothing new.
"""

import hashlib
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError

from leadops.actions import store
from leadops.actions.envelope import (
    ENVELOPE_SCHEMA,
    BasisSearch,
    CrmBasis,
    LeadAction,
    LeadPayload,
    LeadRef,
    LeadTarget,
    RecordRef,
    TaskAction,
    TaskPayload,
    TaskTarget,
    lead_key,
    task_key,
)
from leadops.crm.search import SearchValidationError, parse_search_criteria
from leadops.duplicates import DuplicateAssessment, plan_duplicate_searches
from leadops.email_address import InvalidEmailError, parse_email
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import EnquiryResult

logger = logging.getLogger(__name__)

# Values written to new Leads and Tasks. Salesforce validates picklist values on write.
LEAD_SOURCE = "Email"
LEAD_STATUS = "Open - Not Contacted"
TASK_STATUS = "Not Started"
TASK_SUBJECT = "Follow up on enquiry"
TASK_PRIORITY = {"high": "High", "medium": "Normal", "low": "Low"}

LeadSkip = Literal[
    "extraction_blocked",
    "not_qualified",
    "lookup_not_run",
    "lookup_failed",
    "lookup_incomplete",
    "crm_match_found",
    "company_missing",
    "email_not_extracted",
    "contact_name_missing",
    "plan_mismatch",
    "search_not_revalidatable",
    "invalid_lead_fields",
    "invalid_enquiry_id",
]
TaskSkip = Literal[
    "no_followup_recommended",
    "lead_not_proposed",
    "target_not_person",
    "lookup_incomplete",
    "plan_mismatch",
    "search_not_revalidatable",
    "invalid_task_fields",
]


class ProposalPlan(BaseModel):
    """The proposals for one enquiry, and why any was not made."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lead: LeadAction | None = None
    task: TaskAction | None = None
    lead_skip: LeadSkip | None = None
    task_skip: TaskSkip | None = None


@dataclass(frozen=True)
class StoredProposals:
    lead_row: int | None
    task_row: int | None
    created: bool


class _Skip(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def action_id_for(gmail_id: str, kind: str) -> UUID:
    """A version 4 UUID derived from the enquiry and action kind."""
    digest = hashlib.sha256(f"leadops-action:{gmail_id}:{kind}".encode()).digest()
    return UUID(bytes=digest[:16], version=4)


def build_proposals(result: EnquiryResult, email: RawEmail) -> ProposalPlan:
    if email.gmail_id != result.gmail_id:
        raise ValueError("The email is not the one the result was built from")
    lead: LeadAction | None = None
    task: TaskAction | None = None
    lead_skip: str | None = None
    task_skip: str | None = None
    try:
        lead = _lead(result, email)
    except _Skip as skip:
        lead_skip = skip.code
    try:
        task = _task(result, email, lead, lead_skip)
    except _Skip as skip:
        task_skip = skip.code
    plan = ProposalPlan(lead=lead, task=task, lead_skip=lead_skip, task_skip=task_skip)
    logger.info(
        "Proposals for %s: lead=%s task=%s",
        result.gmail_id,
        "proposed" if lead else lead_skip,
        "proposed" if task else task_skip,
    )
    return plan


def _lead(result: EnquiryResult, email: RawEmail) -> LeadAction:
    extraction = result.extraction
    if extraction.blocked or extraction.result is None:
        raise _Skip("extraction_blocked")
    qualification = result.qualification
    if qualification is None or qualification.classification != "qualified":
        raise _Skip("not_qualified")
    _require_complete_no_match(result.duplicates)
    details = extraction.result.details
    if not details.company_name:
        raise _Skip("company_missing")
    if qualification.contact.source != "extracted" or not details.email:
        raise _Skip("email_not_extracted")
    if not details.contact_name or not details.contact_name.split():
        raise _Skip("contact_name_missing")
    searches = _basis_searches(result, email)
    first_name, last_name = _split_name(details.contact_name)
    try:
        address = parse_email(details.email.strip())
        enquiry_key = lead_key(result.gmail_id)
    except InvalidEmailError:
        raise _Skip("email_not_extracted") from None
    except ValueError:
        raise _Skip("invalid_enquiry_id") from None
    try:
        return LeadAction(
            schema_version=ENVELOPE_SCHEMA,
            action_id=action_id_for(result.gmail_id, "crm.create_lead"),
            version=1,
            enquiry_id=result.gmail_id,
            basis=CrmBasis(duplicate_status="no_match", searches=searches, candidate_ids=()),
            review_flags=("name_split_suggested",),
            kind="crm.create_lead",
            target=LeadTarget(sobject="Lead", key_field="LeadOps_Key__c", key=enquiry_key),
            payload=LeadPayload(
                first_name=first_name,
                last_name=last_name,
                company=details.company_name.strip(),
                email=address.normalized,
                lead_source=LEAD_SOURCE,
                status=LEAD_STATUS,
                allow_duplicate_save=False,
            ),
        )
    except ValidationError:
        raise _Skip("invalid_lead_fields") from None


def _require_complete_no_match(duplicates: DuplicateAssessment | None) -> None:
    if duplicates is None:
        raise _Skip("lookup_not_run")
    if duplicates.status == "lookup_failed" or duplicates.failed:
        raise _Skip("lookup_failed")
    if duplicates.status == "incomplete_search" or duplicates.truncated or not duplicates.searched:
        raise _Skip("lookup_incomplete")
    if (
        duplicates.status != "no_match"
        or duplicates.reason != "nothing_found"
        or duplicates.candidates
    ):
        raise _Skip("crm_match_found")


def _split_name(name: str) -> tuple[str | None, str]:
    """A suggested split: the last word is the last name, the rest the first name."""
    words = name.split()
    first = " ".join(words[:-1]) or None
    return first, words[-1]


def _basis_searches(result: EnquiryResult, email: RawEmail) -> tuple[BasisSearch, ...]:
    """The searches the lookup ran, rebuilt and validated for re-running at execution."""
    if result.extraction.result is None or result.duplicates is None:
        raise _Skip("plan_mismatch")
    plan = plan_duplicate_searches(result.extraction.result.details, email)
    kinds = tuple(dict.fromkeys(search.kind for search in plan.searches))
    if kinds != result.duplicates.searched or not plan.searches:
        raise _Skip("plan_mismatch")
    searches: list[BasisSearch] = []
    for planned in plan.searches:
        ((criterion, value),) = planned.arguments.items()
        try:
            criteria = parse_search_criteria(**{criterion: value})
            searches.append(BasisSearch(criterion=criterion, value=getattr(criteria, criterion)))
        except (SearchValidationError, ValidationError, ValueError):
            raise _Skip("search_not_revalidatable") from None
    return tuple(searches)


def _task(
    result: EnquiryResult, email: RawEmail, lead: LeadAction | None, lead_skip: str | None
) -> TaskAction:
    if "consider_followup_task" not in result.recommendations.actions:
        raise _Skip("no_followup_recommended")
    qualification = result.qualification
    duplicates = result.duplicates
    if qualification is None or duplicates is None:
        raise _Skip("no_followup_recommended")
    if duplicates.truncated or duplicates.failed:
        raise _Skip("lookup_incomplete")
    action_id = action_id_for(result.gmail_id, "crm.create_followup_task")
    exact = duplicates.status == "exact_match"
    if exact:
        primary = duplicates.primary_record_id or ""
        if not primary.startswith(("00Q", "003")):
            raise _Skip("target_not_person")
        searches = _basis_searches(result, email)
    elif lead is not None:
        searches = lead.basis.searches
    else:
        raise _Skip("lead_not_proposed")
    try:
        if exact:
            basis = CrmBasis(
                duplicate_status="exact_match",
                searches=searches,
                candidate_ids=tuple(candidate.record_id for candidate in duplicates.candidates),
            )
            who: LeadRef | RecordRef = RecordRef(record_id=primary)
        else:
            basis = CrmBasis(duplicate_status="no_match", searches=searches, candidate_ids=())
            who = LeadRef(lead_key=lead.target.key)  # type: ignore[union-attr]
        return TaskAction(
            schema_version=ENVELOPE_SCHEMA,
            action_id=action_id,
            version=1,
            enquiry_id=result.gmail_id,
            basis=basis,
            review_flags=(),
            kind="crm.create_followup_task",
            target=TaskTarget(
                sobject="Task", key_field="LeadOps_Action_Key__c", key=task_key(action_id)
            ),
            payload=TaskPayload(
                who=who,
                subject=_subject(result),
                priority=TASK_PRIORITY[qualification.priority or "medium"],
                status=TASK_STATUS,
            ),
        )
    except ValidationError:
        raise _Skip("invalid_task_fields") from None


def _subject(result: EnquiryResult) -> str:
    """A fixed subject naming the first matched offered profile service, if any."""
    matches = result.qualification.service_matches if result.qualification else ()
    services = [match.service for match in matches if match.scope == "offered"]
    return f"{TASK_SUBJECT}: {services[0]}" if services else TASK_SUBJECT


def store_proposals(
    conn: sqlite3.Connection, plan: ProposalPlan, *, actor: str, now: datetime
) -> StoredProposals:
    """Store the plan's proposals as proposed actions; a stored plan is not stored again.

    A Task for a new Lead depends on the Lead's row. Both are stored in one
    transaction, so a plan is never half stored.
    """
    envelopes = [envelope for envelope in (plan.lead, plan.task) if envelope is not None]
    if not envelopes:
        return StoredProposals(None, None, False)
    existing = _existing(conn, plan)
    if existing is not None:
        return existing
    try:
        lead_row, task_row = store.insert_proposals(
            conn, plan.lead, plan.task, actor=actor, now=now
        )
    except sqlite3.IntegrityError:
        # Stored concurrently by another process, or an action with the same key is live.
        existing = _existing(conn, plan)
        if existing is None:
            raise
        return existing
    return StoredProposals(lead_row, task_row, True)


def _existing(conn: sqlite3.Connection, plan: ProposalPlan) -> StoredProposals | None:
    rows: list[int | None] = []
    for envelope in (plan.lead, plan.task):
        row = None
        if envelope is not None:
            found = conn.execute(
                "SELECT max(row_id) FROM actions WHERE action_id = ?",
                (str(envelope.action_id),),
            ).fetchone()[0]
            row = found
        rows.append(row)
    if all(row is None for row in rows):
        return None
    return StoredProposals(rows[0], rows[1], False)
