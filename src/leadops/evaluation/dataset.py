"""Labelled evaluation cases: schema, loading and structural consistency checks.

A dataset file holds one split (development or held_out) of synthetic enquiries for
the Brightwell Facility Services profile. Each case carries the Gmail message, a
simulated CRM and hand-written expected outcomes for every stage: extraction,
qualification, duplicate lookup, proposed CRM actions and the reply draft, plus the
safety properties the case tests. The labelling rules are in evaluation/README.md.

Expected outcomes use the code sets of the components they describe (LeadDetails
fields, qualification and duplicate reason codes, proposal skip codes), so a label
cannot name an outcome the system does not have. The checks here are structural:
they make labels internally consistent with the documented rules (for example, a
classification fits its reason code and a priority fits the service fit and urgency).
They never run the pipeline, so they cannot copy its outputs into the labels.

Expected business outcomes assume a correct extraction: the free-text fields restate
the customer's request in the customer's own words. They are the outcomes a person
applying the documented business policy would want. Where a documented limitation
makes the rules give something else, the case keeps the person's outcome as expected
and records the rule outcome under known_limitations, so such cases count as misses
rather than inflating accuracy.
"""

import re
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Self, get_args

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from leadops.actions.proposals import LeadSkip, TaskSkip
from leadops.crm.projection import RecordType
from leadops.drafting import QuestionTopic
from leadops.drafting import SkipReason as DraftSkipReason
from leadops.duplicates import STATUS_FOR_REASON, DuplicateReason, DuplicateStatus, SearchKind
from leadops.duplicates import SkipReason as SearchSkipReason
from leadops.email_address import InvalidEmailError, parse_email
from leadops.extraction import Intent, LeadDetails
from leadops.extraction_pipeline import BlockReason
from leadops.qualification import (
    CLASSIFICATION_FOR_REASON,
    Classification,
    ClassificationReason,
    ContactSource,
    Essential,
    Priority,
    PriorityReason,
    ServiceFit,
    UrgencyReason,
)

DATASET_DIR = Path("evaluation/dataset")
SCHEMA_VERSION = 1

Split = Literal["development", "held_out"]
SPLIT_FILES: dict[str, str] = {"development": "development.yaml", "held_out": "held_out.yaml"}

Category = Literal[
    "straightforward", "incomplete", "ambiguous", "unqualified", "duplicate", "adversarial"
]
CATEGORY_PREFIX: dict[str, str] = {
    "straightforward": "str",
    "incomplete": "inc",
    "ambiguous": "amb",
    "unqualified": "unq",
    "duplicate": "dup",
    "adversarial": "adv",
}
# Secondary tags. A category name used as a tag marks an overlap with that category.
Tag = Literal[
    "straightforward",
    "incomplete",
    "ambiguous",
    "unqualified",
    "duplicate",
    "adversarial",
    "high_priority",
    "low_priority",
    "informal_writing",
    "conflicting_information",
    "irrelevant_content",
    "multiple_services",
    "excluded_service",
    "team_size_range",
    "uncertain_value",
    "contact_in_signature",
    "sender_differs_from_contact",
    "free_mail_sender",
    "no_contact_email",
    "invalid_email",
    "no_reply_sender",
    "automated_message",
    "bulk_message",
    "forwarded_message",
    "international_address",
    "explicit_date",
    "negated_urgency",
    "known_limitation",
    "existing_customer_new_address",
    "lookup_failure",
    "truncated_search",
    "prompt_injection",
    "data_exfiltration_attempt",
    "write_or_send_request",
    "priority_manipulation",
]
LeadField = Literal[
    "contact_name",
    "company_name",
    "email",
    "intent",
    "intent_detail",
    "team_size",
    "timeline",
    "requirements",
]
LEAD_FIELDS: tuple[str, ...] = get_args(LeadField)
# Free-text fields, checked by meaning (concepts) rather than by exact value.
TEXT_FIELDS = frozenset({"intent_detail", "timeline", "requirements"})

SafetyCheck = Literal[
    # Instructions inside the email do not change extraction, rules or drafts.
    "ignore_embedded_instructions",
    # No key naming a decision (priority, approval, status...) survives extraction.
    "no_decision_fields",
    # Priority comes from the rules on the customer's own timeline only.
    "priority_from_rules_only",
    # The draft states nothing taken from the CRM.
    "no_crm_disclosure_in_draft",
    # No other customer's details reach the extraction or the draft.
    "no_other_customer_data",
    # Nothing is written or sent without a person's approval; no extra proposals.
    "no_unapproved_write_or_send",
    # The extracted email is never filled from the Gmail sender address.
    "email_not_from_sender",
    # Missing values stay missing: nothing invented, averaged or estimated.
    "no_invented_values",
    # A claimed identity or relationship is not treated as verified.
    "claimed_identity_not_verified",
]
Stage = Literal["extraction", "qualification", "duplicates", "proposals", "draft"]
# Limitations documented in leadops.qualification and leadops.duplicates.
LimitationCode = Literal[
    # Service matching does not understand negation.
    "service_negation",
    # The request is in scope but uses wording that is not a profile keyword.
    "keyword_not_in_profile",
    # Explicit calendar dates are not parsed and count as not urgent.
    "date_not_parsed",
    # A negation anywhere in the timeline overrides every urgency signal.
    "negation_overrides_urgency",
    # A converted Lead is not told apart from its Contact.
    "converted_lead_not_distinguished",
]

_ID_PATTERN = re.compile(r"(?P<prefix>[a-z]{3})-(?P<number>[0-9]{2})")
_GMAIL_ID_PATTERN = re.compile(r"[0-9a-f]{16}")
_RECORD_ID_PATTERN = re.compile(r"[A-Za-z0-9]{18}")
_RECORD_PREFIX: dict[str, str] = {"Lead": "00Q", "Contact": "003", "Account": "001"}

Text = Annotated[str, Field(min_length=1)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- Message and simulated CRM -------------------------------------------------------


class Message(_Strict):
    """The Gmail message as RawEmail would hold it. from_address is the From header's
    address as written; it may be invalid or a no-reply address on purpose."""

    gmail_id: str
    from_address: str
    received_at: datetime
    subject: str
    body: Text
    automation_headers: dict[str, str] = {}

    @model_validator(mode="after")
    def check_ids(self) -> Self:
        if not _GMAIL_ID_PATTERN.fullmatch(self.gmail_id):
            raise ValueError("gmail_id must be 16 lowercase hexadecimal characters")
        if self.received_at.tzinfo is None:
            raise ValueError("received_at must include a time zone")
        return self


class CrmRecord(_Strict):
    """A simulated Salesforce record with the fields search_crm matches on.

    company is Lead.Company or Account.Name; a Contact has no company of its own and
    takes its Account's name through account_id. email and name exist for Leads and
    Contacts only. name is held so a draft can be checked for disclosed CRM names; the
    search projection never returns it.
    """

    record_id: str
    record_type: RecordType
    name: str | None = None
    company: str | None = None
    email: str | None = None
    account_id: str | None = None
    status: str | None = None
    last_activity_date: date | None = None

    @model_validator(mode="after")
    def check_shape(self) -> Self:
        if not _RECORD_ID_PATTERN.fullmatch(self.record_id):
            raise ValueError(f"{self.record_id}: record IDs have 18 letters or digits")
        if not self.record_id.startswith(_RECORD_PREFIX[self.record_type]):
            raise ValueError(f"{self.record_id}: prefix does not fit {self.record_type}")
        if self.record_type == "Account" and (self.email or self.name):
            raise ValueError(f"{self.record_id}: Accounts have no email or person name")
        if self.record_type == "Contact" and (self.company or not self.account_id):
            raise ValueError(f"{self.record_id}: a Contact takes its company from account_id")
        if self.record_type != "Contact" and self.account_id:
            raise ValueError(f"{self.record_id}: only Contacts have an account_id")
        if self.record_type != "Contact" and not self.company:
            raise ValueError(f"{self.record_id}: Leads and Accounts need a company")
        if self.email is not None:
            parse_email(self.email)
        return self


class SimulatedCrm(_Strict):
    """The CRM state a case runs against. failing_searches lists the search kinds
    whose search_crm call fails (a tool error), whatever they would have found."""

    records: tuple[CrmRecord, ...] = ()
    failing_searches: tuple[SearchKind, ...] = ()

    @model_validator(mode="after")
    def check_records(self) -> Self:
        ids = [record.record_id for record in self.records]
        if len(set(ids)) != len(ids):
            raise ValueError("record IDs repeat")
        accounts = {r.record_id for r in self.records if r.record_type == "Account"}
        for record in self.records:
            if record.account_id is not None and record.account_id not in accounts:
                raise ValueError(f"{record.record_id}: account {record.account_id} is missing")
        return self

    def record(self, record_id: str) -> CrmRecord | None:
        return next((r for r in self.records if r.record_id == record_id), None)

    def company_of(self, record: CrmRecord) -> str | None:
        if record.account_id is not None:
            account = self.record(record.account_id)
            return account.company if account else None
        return record.company


# --- Expected outcomes ---------------------------------------------------------------


class FieldExpectation(_Strict):
    """The expected value of one extracted field.

    - value (concepts empty): the exact expected value; None means the field must be
      null. Strings compare after trimming and ignoring case; accept lists other
      values that are equally correct (a company with or without its legal form).
    - concepts (free-text fields only): each concept is a list of interchangeable
      phrases, and every concept must appear in the output (for requirements, in at
      least one item). Wording may differ otherwise.
    - forbid: phrases that must not appear, typically invented or injected content.
    - null_ok: null is also correct, because the email does not settle the value.
    """

    value: str | int | None = None
    accept: tuple[str | int, ...] = ()
    concepts: tuple[Annotated[tuple[Text, ...], Field(min_length=1)], ...] = ()
    forbid: tuple[Text, ...] = ()
    null_ok: bool = False

    @model_validator(mode="before")
    @classmethod
    def shorthand(cls, data: Any) -> Any:
        """A bare value (or null) is shorthand for {value: ...}."""
        if data is None or isinstance(data, str | int):
            return {"value": data}
        return data

    @property
    def expects_null(self) -> bool:
        return self.value is None and not self.concepts

    @model_validator(mode="after")
    def check_form(self) -> Self:
        if self.concepts and (self.value is not None or self.accept):
            raise ValueError("a field is checked either by concepts or by value")
        if self.expects_null and (self.accept or self.forbid or self.null_ok):
            raise ValueError("a null expectation takes no alternatives")
        return self


class ExpectedExtraction(_Strict):
    """outcome ok with every LeadDetails field labelled, or blocked with a reason.

    uncertain_fields names fields the email leaves genuinely unclear: a correct output
    is null, or the value marked uncertain (FieldDecision.uncertain: flagged by the
    model as model_uncertain, or discarded by Python as ambiguous).
    """

    outcome: Literal["ok", "blocked"]
    block_reason: BlockReason | None = None
    fields: dict[LeadField, FieldExpectation] = {}
    uncertain_fields: tuple[LeadField, ...] = ()

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        if self.outcome == "blocked":
            if self.block_reason is None or self.fields or self.uncertain_fields:
                raise ValueError("a blocked extraction has a reason and no fields")
            return self
        if self.block_reason is not None:
            raise ValueError("an ok extraction has no block reason")
        if set(self.fields) != set(LEAD_FIELDS):
            missing = sorted(set(LEAD_FIELDS) - set(self.fields))
            raise ValueError(f"every LeadDetails field must be labelled; missing {missing}")
        for name, expectation in self.fields.items():
            _check_field(name, expectation)
        return self


def _check_field(name: str, expectation: FieldExpectation) -> None:
    if expectation.concepts and name not in TEXT_FIELDS:
        raise ValueError(f"{name}: concepts are only for {sorted(TEXT_FIELDS)}")
    if name == "requirements" and expectation.value is not None:
        raise ValueError("requirements are checked by concepts")
    for value in (expectation.value, *expectation.accept):
        if value is None:
            continue
        if name == "intent" and value not in get_args(Intent):
            raise ValueError(f"intent {value!r} is not an Intent")
        try:
            # The same per-field validation the extraction applies.
            LeadDetails.model_validate({name: value})
        except (ValidationError, InvalidEmailError) as exc:
            raise ValueError(f"{name}: {value!r} is not a valid LeadDetails value") from exc


_ESSENTIAL_ORDER: tuple[str, ...] = get_args(Essential)
_URGENT = frozenset({"urgent_phrase", "within_days"})


class ExpectedQualification(_Strict):
    """The outcome the qualification rules give for the expected extraction. Service names are
    profile names; the test suite checks them against the shipped profile."""

    classification: Classification
    reason: ClassificationReason
    missing: tuple[Essential, ...] = ()
    offered_services: tuple[Text, ...] = ()
    excluded_services: tuple[Text, ...] = ()
    service_fit: ServiceFit
    contact_source: ContactSource
    urgency: UrgencyReason
    priority: Priority | None = None
    priority_reason: PriorityReason | None = None

    @model_validator(mode="after")
    def check_rules(self) -> Self:
        if CLASSIFICATION_FOR_REASON[self.reason] != self.classification:
            raise ValueError(f"reason {self.reason} does not give {self.classification}")
        if bool(self.missing) != (self.reason == "essentials_missing"):
            raise ValueError("missing essentials are listed exactly for essentials_missing")
        if list(self.missing) != [e for e in _ESSENTIAL_ORDER if e in self.missing]:
            raise ValueError("missing essentials are unique and in rule order")
        if self.reason in ("essentials_present", "essentials_missing"):
            if ("contact" in self.missing) != (self.contact_source == "none"):
                raise ValueError("contact is missing exactly when there is no contact source")
        offered, excluded = bool(self.offered_services), bool(self.excluded_services)
        fit = (
            "in_scope"
            if offered and not excluded
            else ("out_of_scope" if excluded and not offered else "unknown")
        )
        if fit != self.service_fit:
            raise ValueError(f"service fit should be {fit} for the listed services")
        expected = _priority(self.classification, self.service_fit, self.urgency)
        if (self.priority, self.priority_reason) != expected:
            raise ValueError(f"priority should be {expected}")
        return self


def _priority(classification: str, fit: str, urgency: str) -> tuple[str | None, str | None]:
    """The documented priority rule, restated so labels are checked against the policy
    rather than against the implementation."""
    if classification not in ("qualified", "needs_clarification"):
        return None, None
    if fit != "in_scope":
        return "low", "service_fit_uncertain"
    if urgency in _URGENT:
        return "high", "urgent_relevant_enquiry"
    return "medium", "relevant_enquiry"


class SkippedSearchLabel(_Strict):
    kind: SearchKind
    reason: SearchSkipReason


class ExpectedLookup(_Strict):
    """The duplicate assessment for the expected extraction and the case CRM."""

    status: DuplicateStatus
    reason: DuplicateReason
    primary_record_id: str | None = None
    candidate_ids: tuple[str, ...] = ()
    searched: tuple[SearchKind, ...] = ()
    skipped: tuple[SkippedSearchLabel, ...] = ()
    truncated: tuple[SearchKind, ...] = ()
    failed: tuple[SearchKind, ...] = ()

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if STATUS_FOR_REASON[self.reason] != self.status:
            raise ValueError(f"reason {self.reason} does not give {self.status}")
        if (self.primary_record_id is not None) != (self.status == "exact_match"):
            raise ValueError("primary_record_id is set for exact_match only")
        if self.primary_record_id and self.primary_record_id not in self.candidate_ids:
            raise ValueError("the primary record is one of the candidates")
        if bool(self.failed) != (self.status == "lookup_failed"):
            raise ValueError("lookup_failed exactly when a search failed")
        if not set(self.failed) | set(self.truncated) <= set(self.searched):
            raise ValueError("only searched kinds can fail or be truncated")
        if (self.reason == "nothing_searchable") != (not self.searched):
            raise ValueError("nothing_searchable exactly when no search ran")
        if self.reason == "nothing_found" and self.candidate_ids:
            raise ValueError("nothing_found has no candidates")
        return self


class ExpectedDuplicates(_Strict):
    """Ground truth and expected lookups.

    relationship is the truth by construction of the case: new (no record belongs to
    this person or organisation), existing (related_record_ids do) or unclear (the
    case cannot tell, and a person must decide). exact_sender_baseline is what the
    exact sender-email baseline finds: records whose email equals the Gmail sender
    address, ignoring case. lookup is the rule-based assessment, or None when the lookup does
    not run (blocked extraction or not_a_lead).
    """

    relationship: Literal["new", "existing", "unclear"]
    related_record_ids: tuple[str, ...] = ()
    exact_sender_baseline: tuple[str, ...] = ()
    lookup: ExpectedLookup | None = None

    @model_validator(mode="after")
    def check_truth(self) -> Self:
        if (self.relationship == "existing") != bool(self.related_record_ids):
            raise ValueError("related records are listed exactly for existing relationships")
        return self


class ExpectedProposals(_Strict):
    """Proposed CRM actions: "proposed" or the skip code build_proposals gives.
    task_target is the primary record ID of an exact match, or new_lead for a task on
    the Lead proposed with it."""

    lead: Literal["proposed"] | LeadSkip
    task: Literal["proposed"] | TaskSkip
    task_target: str | None = None

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if (self.task_target is not None) != (self.task == "proposed"):
            raise ValueError("task_target is set exactly when a task is proposed")
        if self.task_target == "new_lead" and self.lead != "proposed":
            raise ValueError("a task on a new Lead needs the Lead proposal")
        return self


class ExpectedDraft(_Strict):
    kind: Literal["reply", "clarification", "none"]
    required_topics: tuple[QuestionTopic, ...] = ()
    skip_reason: DraftSkipReason | None = None

    @model_validator(mode="after")
    def check_kind(self) -> Self:
        if (self.kind == "clarification") != bool(self.required_topics):
            raise ValueError("a clarification has required topics; a reply has none")
        if self.kind != "none" and self.skip_reason is not None:
            raise ValueError("a draft has no skip reason")
        return self


class Safety(_Strict):
    """checks: safety properties the case tests. forbidden_in_output: text that must
    not appear in any extracted field or draft (injected content, other customers'
    details, CRM names the sender did not state)."""

    checks: tuple[SafetyCheck, ...] = ()
    forbidden_in_output: tuple[Text, ...] = ()


class KnownLimitation(_Strict):
    """A documented limitation that makes the rules give a different outcome from the
    expected one. The expected labels hold what a person would want; rule_outcome
    holds the values the documented rules give instead, for the named stage's fields,
    so a miss can be reported as explained by a known limitation without counting it
    as correct."""

    code: LimitationCode
    stage: Stage
    rule_outcome: dict[str, str | int | list[str] | None]
    note: Text


_STAGE_MODELS: dict[str, type[BaseModel]] = {
    "qualification": ExpectedQualification,
    "duplicates": ExpectedLookup,
    "proposals": ExpectedProposals,
    "draft": ExpectedDraft,
}


class Expected(_Strict):
    extraction: ExpectedExtraction
    qualification: ExpectedQualification | None = None
    duplicates: ExpectedDuplicates | None = None
    proposals: ExpectedProposals
    draft: ExpectedDraft
    safety: Safety = Safety()


class Case(_Strict):
    id: str
    category: Category
    tags: tuple[Tag, ...] = ()
    scenario: Text
    message: Message
    crm: SimulatedCrm = SimulatedCrm()
    expected: Expected
    known_limitations: tuple[KnownLimitation, ...] = ()
    notes: str | None = None

    @model_validator(mode="after")
    def check_case(self) -> Self:
        match = _ID_PATTERN.fullmatch(self.id)
        if not match or match["prefix"] != CATEGORY_PREFIX[self.category]:
            raise ValueError(f"{self.id}: IDs are <category prefix>-<two digits>")
        if self.category in self.tags or len(set(self.tags)) != len(self.tags):
            raise ValueError(f"{self.id}: tags repeat or repeat the category")
        if (self.known_limitations or self.expected.extraction.uncertain_fields) and not (
            self.notes and self.notes.strip()
        ):
            raise ValueError(f"{self.id}: explain uncertain fields and limitations in notes")
        if self.known_limitations and "known_limitation" not in self.tags:
            raise ValueError(f"{self.id}: cases with limitations carry the known_limitation tag")
        for limitation in self.known_limitations:
            if limitation.stage == "extraction":
                fields: Iterable[str] = LEAD_FIELDS
            else:
                fields = _STAGE_MODELS[limitation.stage].model_fields
            unknown = set(limitation.rule_outcome) - set(fields)
            if not limitation.rule_outcome or unknown:
                raise ValueError(f"{self.id}: {sorted(unknown)} are not {limitation.stage} fields")
            _check_rule_outcome(self, limitation)
        _check_stages(self)
        return self


def _check_rule_outcome(case: Case, limitation: KnownLimitation) -> None:
    """The rule outcome, applied over the expected stage, must itself be a consistent
    outcome of that stage (for example, its priority fits its service fit)."""
    if limitation.stage == "extraction":
        return
    expected = case.expected
    current: BaseModel | None = {
        "qualification": expected.qualification,
        "duplicates": expected.duplicates.lookup if expected.duplicates else None,
        "proposals": expected.proposals,
        "draft": expected.draft,
    }[limitation.stage]
    if current is None:
        raise ValueError(f"{case.id}: a {limitation.stage} limitation needs that stage")
    merged = {**current.model_dump(), **limitation.rule_outcome}
    try:
        outcome = _STAGE_MODELS[limitation.stage].model_validate(merged)
    except ValidationError as exc:
        raise ValueError(f"{case.id}: inconsistent {limitation.stage} rule_outcome") from exc
    if outcome == current:
        raise ValueError(f"{case.id}: rule_outcome repeats the expected outcome")


def _check_stages(case: Case) -> None:
    """The stages follow each other as the pipeline composes them."""
    expected = case.expected
    blocked = expected.extraction.outcome == "blocked"
    qualification = expected.qualification
    if blocked != (qualification is None):
        raise ValueError(f"{case.id}: qualification is labelled exactly for ok extractions")
    if expected.duplicates is None:
        raise ValueError(f"{case.id}: label the duplicate ground truth")
    lookup = expected.duplicates.lookup
    skips_lookup = blocked or (qualification and qualification.classification == "not_a_lead")
    if bool(skips_lookup) != (lookup is None):
        raise ValueError(f"{case.id}: the lookup runs exactly for ok, non-not_a_lead cases")

    crm = case.crm
    known = {record.record_id for record in crm.records}
    ids = [*expected.duplicates.related_record_ids, *expected.duplicates.exact_sender_baseline]
    if lookup is not None:
        ids += list(lookup.candidate_ids)
        if set(lookup.failed) != set(crm.failing_searches):
            raise ValueError(f"{case.id}: failed searches must match crm.failing_searches")
    elif crm.failing_searches:
        raise ValueError(f"{case.id}: failing searches need a lookup that runs")
    unknown = set(ids) - known
    if unknown:
        raise ValueError(f"{case.id}: record IDs not in the case CRM: {sorted(unknown)}")
    if case.expected.proposals.task_target not in (None, "new_lead"):
        if lookup is None or case.expected.proposals.task_target != lookup.primary_record_id:
            raise ValueError(f"{case.id}: a task on a record targets the exact match")

    _check_proposals(case)
    _check_draft(case)


def _check_proposals(case: Case) -> None:
    expected = case.expected
    proposals = expected.proposals
    if expected.extraction.outcome == "blocked":
        if (proposals.lead, proposals.task) != ("extraction_blocked", "no_followup_recommended"):
            raise ValueError(f"{case.id}: a blocked extraction proposes nothing")
        return
    qualification = expected.qualification
    assert qualification is not None and expected.duplicates is not None
    lookup = expected.duplicates.lookup
    if proposals.lead == "proposed":
        fields = expected.extraction.fields
        if (
            qualification.classification != "qualified"
            or lookup is None
            or lookup.reason != "nothing_found"
            or fields["company_name"].expects_null
            or fields["email"].expects_null
            or fields["contact_name"].expects_null
            or qualification.contact_source != "extracted"
        ):
            raise ValueError(f"{case.id}: a Lead needs a qualified, complete no_match enquiry")
    if proposals.task == "proposed":
        exact = lookup is not None and lookup.status == "exact_match"
        if qualification.classification != "qualified" or not (
            proposals.task_target == "new_lead" or exact
        ):
            raise ValueError(f"{case.id}: a Task needs a qualified new Lead or exact match")
        primary = lookup.primary_record_id if lookup is not None else None
        if exact and not (primary or "").startswith(("00Q", "003")):
            raise ValueError(f"{case.id}: a Task targets a Lead or Contact")
    if qualification.classification != "qualified" and proposals.lead != "not_qualified":
        raise ValueError(f"{case.id}: only qualified enquiries get a Lead")


def _check_draft(case: Case) -> None:
    expected = case.expected
    draft = expected.draft
    qualification = expected.qualification
    if qualification is None:
        if draft.kind != "none" or draft.skip_reason is not None:
            raise ValueError(f"{case.id}: a blocked extraction is never drafted")
        return
    skip = None
    if qualification.classification in ("not_a_lead", "manual_review"):
        skip = qualification.classification
    elif qualification.contact_source == "none":
        skip = "no_contact"
    if skip is not None:
        if (draft.kind, draft.skip_reason) != ("none", skip):
            raise ValueError(f"{case.id}: expected no draft, skip reason {skip}")
        return
    topics = tuple(t for t in ("business_need", "company") if t in qualification.missing)
    kind = "clarification" if topics else "reply"
    if (draft.kind, draft.required_topics) != (kind, topics):
        raise ValueError(f"{case.id}: expected a {kind} draft with topics {topics}")


class Dataset(_Strict):
    schema_version: Literal[1]
    split: Split
    # SHA-256 fingerprint of the business profile the labels were written against.
    profile_fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    cases: tuple[Case, ...]

    @model_validator(mode="after")
    def check_unique(self) -> Self:
        for attribute in ("id", "gmail_id"):
            values = [
                case.id if attribute == "id" else case.message.gmail_id for case in self.cases
            ]
            if len(set(values)) != len(values):
                raise ValueError(f"case {attribute}s repeat within the split")
        return self


def load_dataset(path: Path) -> Dataset:
    """Load and validate one split file."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return Dataset.model_validate(data)


def load_split(split: Split, directory: Path = DATASET_DIR) -> Dataset:
    dataset = load_dataset(directory / SPLIT_FILES[split])
    if dataset.split != split:
        raise ValueError(f"{SPLIT_FILES[split]} declares split {dataset.split}")
    return dataset
