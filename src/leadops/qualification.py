"""Deterministic qualification of an extracted enquiry.

qualify() turns an ok extraction outcome, signals from the Gmail message and the
business profile into a QualificationResult: a classification with one reason
code, the essentials that are missing, the service fit, the contact decision, the
urgency decision and a priority. Everything is decided by the rules below; the model
only supplied the extracted fields, never a decision.

A result holds only codes, field names, profile names and phrases, and the profile
fingerprint. It never holds text from the email or the extraction, so it is safe to
log and to pass on as categorical information.

Classification rules, first match wins:
1. Automated message (Auto-Submitted, Precedence: auto_reply, mailer-daemon or
   postmaster sender): not_a_lead.
2. Bulk message (List-Id, List-Unsubscribe, Precedence: bulk, list or junk):
   manual_review when the extraction shows a sales enquiry or an offered service
   matched (the evidence conflicts), otherwise not_a_lead.
3. Support request: not_a_lead, reason support_request (for a later support workflow).
4. Partnership: manual_review.
5. Intent other: manual_review when an offered service matched, otherwise not_a_lead.
6. Intent sales_enquiry or unknown, matching both offered and excluded services:
   manual_review; matching excluded services only: not_a_lead (out of scope).
7. Essentials: a clear business need (intent sales_enquiry and an offered service
   matched), a usable contact (see decide_contact) and a company name. All present:
   qualified. Otherwise needs_clarification, listing what is missing.

Priority (priority_for) applies only to qualified and needs_clarification enquiries:
low when the service fit is not in scope, high when it is and the timeline states
explicit urgency, medium otherwise. Missing contact or company details never lower
it, and complete details never raise it.

Known limitations: service matching does not understand negation ("we do not need
window cleaning" still matches); explicit calendar dates in the timeline are not
parsed and count as not urgent; the profile's service_area is not checked.
"""

import re
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from leadops.business_profile import (
    BusinessProfile,
    UrgencyRules,
    contains_phrase,
    normalize_text,
)
from leadops.email_address import InvalidEmailError, parse_email
from leadops.extraction import EmailStatus, ExtractionResult, Intent, LeadDetails
from leadops.extraction_pipeline import ExtractionOutcome
from leadops.integrations.gmail_adapter import RawEmail

Classification = Literal["qualified", "needs_clarification", "not_a_lead", "manual_review"]
ClassificationReason = Literal[
    "automated_message",
    "bulk_message",
    "conflict_bulk_vs_enquiry",
    "support_request",
    "partnership",
    "not_an_enquiry",
    "conflict_intent_vs_service",
    "out_of_scope_service",
    "conflict_service_scope",
    "essentials_present",
    "essentials_missing",
]
Essential = Literal["business_need", "contact", "company"]
ServiceFit = Literal["in_scope", "unknown", "out_of_scope"]
ServiceScope = Literal["offered", "excluded"]
MatchField = Literal["intent_detail", "requirements"]
Priority = Literal["high", "medium", "low"]
PriorityReason = Literal["urgent_relevant_enquiry", "relevant_enquiry", "service_fit_uncertain"]
AutomationSignal = Literal[
    "auto_submitted",
    "precedence_automated",
    "daemon_sender",
    "precedence_bulk",
    "list_id",
    "list_unsubscribe",
]
SenderStatus = Literal["valid", "invalid", "missing", "no_reply"]
ContactSource = Literal["extracted", "gmail_sender", "none"]
UrgencyReason = Literal[
    "urgent_phrase", "within_days", "negated", "no_timeline", "no_urgency_found"
]

CLASSIFICATION_FOR_REASON: dict[str, Classification] = {
    "automated_message": "not_a_lead",
    "bulk_message": "not_a_lead",
    "conflict_bulk_vs_enquiry": "manual_review",
    "support_request": "not_a_lead",
    "partnership": "manual_review",
    "not_an_enquiry": "not_a_lead",
    "conflict_intent_vs_service": "manual_review",
    "out_of_scope_service": "not_a_lead",
    "conflict_service_scope": "manual_review",
    "essentials_present": "qualified",
    "essentials_missing": "needs_clarification",
}

_AUTOMATED_SIGNALS = frozenset({"auto_submitted", "precedence_automated", "daemon_sender"})
_BULK_SIGNALS = frozenset({"precedence_bulk", "list_id", "list_unsubscribe"})
_DAEMON_LOCAL_PARTS = frozenset({"mailer-daemon", "postmaster"})
# Compared after case-folding, dropping a +tag and removing "-", "_" and ".".
_NO_REPLY_LOCAL_PARTS = frozenset({"noreply", "donotreply", "mailerdaemon"})
_NO_REPLY_SEPARATORS = re.compile(r"[-_.]")
_BULK_PRECEDENCE = frozenset({"bulk", "list", "junk"})
_AUTOMATED_PRECEDENCE = frozenset({"auto_reply"})

# Lead fields whose model-reported uncertainty matters to these rules.
_RULE_INPUTS = (
    "company_name",
    "email",
    "intent",
    "intent_detail",
    "team_size",
    "timeline",
    "requirements",
)

_NUMBER_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14,
}  # fmt: skip
# Runs on normalized text, so punctuation is already a single space.
_WITHIN = re.compile(
    r"\b(?:within|in|next)\s+([0-9]{1,4}|" + "|".join(_NUMBER_WORDS) + r")\s+(days?|weeks?)\b"
)


class MessageSignals(BaseModel):
    """What the rules use from the Gmail message: the sender's status and identity,
    and automation signals from headers and the sender's local part. No content."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sender_status: SenderStatus
    # The identity form (see leadops.email_address), for valid senders only.
    sender_identity: str | None = None
    automation_signals: tuple[AutomationSignal, ...] = ()

    @model_validator(mode="after")
    def check_sender(self) -> Self:
        if (self.sender_identity is not None) != (self.sender_status == "valid"):
            raise ValueError("sender_identity is required for valid senders and only for them")
        return self

    @property
    def automated(self) -> bool:
        return any(signal in _AUTOMATED_SIGNALS for signal in self.automation_signals)

    @property
    def bulk(self) -> bool:
        return any(signal in _BULK_SIGNALS for signal in self.automation_signals)


class ServiceMatch(BaseModel):
    """A profile service matched in the named extracted fields.

    A match is evidence of possible service fit, not a confirmed customer
    requirement: keyword matching does not understand negation or context. Anything
    that states what the customer asked for must be checked against the validated
    requirements and intent_detail, never derived from matches alone.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    service: str
    scope: ServiceScope
    fields: Annotated[tuple[MatchField, ...], Field(min_length=1)]


class ContactDecision(BaseModel):
    """Which address to contact the enquirer at, recorded explicitly.

    The extracted email comes first. The Gmail sender is used only when the extraction
    has no valid email and the sender is a valid, non-automated address. Neither
    address is copied anywhere; the source names where to read it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: ContactSource
    extracted_status: EmailStatus
    sender_status: SenderStatus
    # Set only when both addresses are valid; information for the reviewer, not a flag.
    differs_from_sender: bool | None = None

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if self.extracted_status == "valid":
            expected: ContactSource = "extracted"
        elif self.sender_status == "valid":
            expected = "gmail_sender"
        else:
            expected = "none"
        if self.source != expected:
            raise ValueError(f"source must be {expected} for these statuses")
        both_valid = self.extracted_status == "valid" and self.sender_status == "valid"
        if (self.differs_from_sender is not None) != both_valid:
            raise ValueError("differs_from_sender is set when both addresses are valid, only then")
        return self


class UrgencyDecision(BaseModel):
    """Whether the extracted timeline states explicit urgency. phrase is the matched
    profile phrase (normalized), days the smallest matched period within the limit."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    urgent: bool
    reason: UrgencyReason
    phrase: str | None = None
    days: Annotated[int, Field(ge=0)] | None = None

    @model_validator(mode="after")
    def check_reason(self) -> Self:
        if self.urgent != (self.reason in ("urgent_phrase", "within_days")):
            raise ValueError(f"urgent does not fit reason {self.reason}")
        if (self.phrase is not None) != (self.reason in ("urgent_phrase", "negated")):
            raise ValueError("phrase is required for urgent_phrase and negated, only for them")
        if (self.days is not None) != (self.reason == "within_days"):
            raise ValueError("days is required for within_days and only for it")
        return self


class QualificationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    classification: Classification
    reason: ClassificationReason
    missing: tuple[Essential, ...] = ()
    service_fit: ServiceFit
    service_matches: tuple[ServiceMatch, ...] = ()
    contact: ContactDecision
    urgency: UrgencyDecision
    # At least two requirements, or one plus a team size. Shown to the reviewer and
    # usable by drafting; it does not affect priority.
    specific_requirements: bool
    priority: Priority | None = None
    priority_reason: PriorityReason | None = None
    automation_signals: tuple[AutomationSignal, ...] = ()
    # Rule inputs the model reported as uncertain; their values were still used.
    uncertain_inputs: tuple[str, ...] = ()
    profile_fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def check_consistency(self) -> Self:
        if self.classification != CLASSIFICATION_FOR_REASON[self.reason]:
            raise ValueError(f"reason {self.reason} does not fit {self.classification}")
        if bool(self.missing) != (self.classification == "needs_clarification"):
            raise ValueError("missing essentials are listed for needs_clarification only")
        if len(set(self.missing)) != len(self.missing):
            raise ValueError("missing essentials repeat")
        if self.service_fit != fit_of(self.service_matches):
            raise ValueError("service_fit does not follow from service_matches")
        if self.classification == "qualified" and (
            self.service_fit != "in_scope" or self.contact.source == "none"
        ):
            raise ValueError("a qualified enquiry needs an in-scope service and a contact")
        if ("contact" in self.missing) != (
            self.reason == "essentials_missing" and self.contact.source == "none"
        ):
            raise ValueError("contact is missing exactly when there is no contact source")
        expected = priority_for(self.classification, self.service_fit, self.urgency)
        if (self.priority, self.priority_reason) != expected:
            raise ValueError("priority does not follow the priority rule")
        return self


def message_signals(email: RawEmail) -> MessageSignals:
    headers = email.automation_headers
    signals: list[AutomationSignal] = []
    auto_submitted = headers.get("auto-submitted")
    if auto_submitted is not None and auto_submitted.split(";")[0].strip() != "no":
        signals.append("auto_submitted")
    precedence = headers.get("precedence")
    if precedence in _AUTOMATED_PRECEDENCE:
        signals.append("precedence_automated")
    elif precedence in _BULK_PRECEDENCE:
        signals.append("precedence_bulk")
    if "list-id" in headers:
        signals.append("list_id")
    if "list-unsubscribe" in headers:
        signals.append("list_unsubscribe")

    address = email.from_address.strip()
    if not address:
        return MessageSignals(sender_status="missing", automation_signals=tuple(signals))
    try:
        sender = parse_email(address)
    except InvalidEmailError:
        return MessageSignals(sender_status="invalid", automation_signals=tuple(signals))
    local = sender.local_part.casefold()
    if local in _DAEMON_LOCAL_PARTS:
        signals.append("daemon_sender")
    compact = _NO_REPLY_SEPARATORS.sub("", local.split("+", 1)[0])
    if local in _DAEMON_LOCAL_PARTS or compact in _NO_REPLY_LOCAL_PARTS:
        return MessageSignals(sender_status="no_reply", automation_signals=tuple(signals))
    return MessageSignals(
        sender_status="valid", sender_identity=sender.identity, automation_signals=tuple(signals)
    )


def match_services(details: LeadDetails, profile: BusinessProfile) -> tuple[ServiceMatch, ...]:
    """Offered services first, then excluded ones, each in profile order. Only
    intent_detail and requirements are searched, never the raw email."""
    texts: list[tuple[MatchField, str]] = []
    if details.intent_detail is not None:
        texts.append(("intent_detail", normalize_text(details.intent_detail)))
    for item in details.requirements or ():
        texts.append(("requirements", normalize_text(item)))

    matches: list[ServiceMatch] = []
    groups: tuple[tuple[ServiceScope, tuple], ...] = (
        ("offered", profile.services),
        ("excluded", profile.excluded_services),
    )
    for scope, services in groups:
        for service in services:
            fields: list[MatchField] = []
            for field, text in texts:
                if field not in fields and any(contains_phrase(text, p) for p in service.phrases):
                    fields.append(field)
            if fields:
                matches.append(
                    ServiceMatch(service=service.name, scope=scope, fields=tuple(fields))
                )
    return tuple(matches)


def fit_of(matches: tuple[ServiceMatch, ...]) -> ServiceFit:
    offered = any(match.scope == "offered" for match in matches)
    excluded = any(match.scope == "excluded" for match in matches)
    if offered and not excluded:
        return "in_scope"
    if excluded and not offered:
        return "out_of_scope"
    return "unknown"


def decide_contact(result: ExtractionResult, signals: MessageSignals) -> ContactDecision:
    extracted_status = result.email_status
    if extracted_status == "valid":
        differs = None
        if signals.sender_identity is not None:
            extracted = parse_email(result.details.email or "")
            differs = extracted.identity != signals.sender_identity
        return ContactDecision(
            source="extracted",
            extracted_status=extracted_status,
            sender_status=signals.sender_status,
            differs_from_sender=differs,
        )
    source: ContactSource = "gmail_sender" if signals.sender_status == "valid" else "none"
    return ContactDecision(
        source=source, extracted_status=extracted_status, sender_status=signals.sender_status
    )


def assess_urgency(timeline: str | None, rules: UrgencyRules) -> UrgencyDecision:
    """A negation anywhere in the timeline overrides every urgency signal."""
    if timeline is None:
        return UrgencyDecision(urgent=False, reason="no_timeline")
    text = normalize_text(timeline)
    for negation in rules.negations:
        phrase = normalize_text(negation)
        if contains_phrase(text, phrase):
            return UrgencyDecision(urgent=False, reason="negated", phrase=phrase)
    for urgent in rules.phrases:
        phrase = normalize_text(urgent)
        if contains_phrase(text, phrase):
            return UrgencyDecision(urgent=True, reason="urgent_phrase", phrase=phrase)
    periods = [_days(amount, unit) for amount, unit in _WITHIN.findall(text)]
    within = [days for days in periods if days <= rules.max_days]
    if within:
        return UrgencyDecision(urgent=True, reason="within_days", days=min(within))
    return UrgencyDecision(urgent=False, reason="no_urgency_found")


def _days(amount: str, unit: str) -> int:
    count = int(amount) if amount.isdigit() else _NUMBER_WORDS[amount]
    return count * 7 if unit.startswith("week") else count


def has_specific_requirements(details: LeadDetails) -> bool:
    count = len(details.requirements or ())
    return count >= 2 or (count == 1 and details.team_size is not None)


def priority_for(
    classification: Classification, service_fit: ServiceFit, urgency: UrgencyDecision
) -> tuple[Priority | None, PriorityReason | None]:
    if classification not in ("qualified", "needs_clarification"):
        return None, None
    if service_fit != "in_scope":
        return "low", "service_fit_uncertain"
    if urgency.urgent:
        return "high", "urgent_relevant_enquiry"
    return "medium", "relevant_enquiry"


def _classify(
    intent: Intent | None,
    matches: tuple[ServiceMatch, ...],
    contact: ContactDecision,
    company_name: str | None,
    signals: MessageSignals,
) -> tuple[ClassificationReason, tuple[Essential, ...]]:
    offered = any(match.scope == "offered" for match in matches)
    excluded = any(match.scope == "excluded" for match in matches)

    if signals.automated:
        return "automated_message", ()
    if signals.bulk:
        looks_like_enquiry = intent == "sales_enquiry" or offered
        return ("conflict_bulk_vs_enquiry" if looks_like_enquiry else "bulk_message"), ()
    if intent == "support_request":
        return "support_request", ()
    if intent == "partnership":
        return "partnership", ()
    if intent == "other":
        return ("conflict_intent_vs_service" if offered else "not_an_enquiry"), ()
    if offered and excluded:
        return "conflict_service_scope", ()
    if excluded:
        return "out_of_scope_service", ()

    missing: list[Essential] = []
    if not (intent == "sales_enquiry" and offered):
        missing.append("business_need")
    if contact.source == "none":
        missing.append("contact")
    if company_name is None:
        missing.append("company")
    return ("essentials_missing" if missing else "essentials_present"), tuple(missing)


def qualify(
    outcome: ExtractionOutcome, signals: MessageSignals, profile: BusinessProfile
) -> QualificationResult:
    """Qualify an ok extraction. Blocked extractions are handled manually and are
    never qualified, so passing one is an error."""
    if outcome.blocked or outcome.result is None:
        raise ValueError("only ok extraction outcomes can be qualified")
    result = outcome.result
    details = result.details

    matches = match_services(details, profile)
    fit = fit_of(matches)
    contact = decide_contact(result, signals)
    urgency = assess_urgency(details.timeline, profile.urgency)
    reason, missing = _classify(details.intent, matches, contact, details.company_name, signals)
    classification = CLASSIFICATION_FOR_REASON[reason]
    priority, priority_reason = priority_for(classification, fit, urgency)
    flagged = {d.field for d in result.decisions if d.outcome == "flagged"}

    return QualificationResult(
        classification=classification,
        reason=reason,
        missing=missing,
        service_fit=fit,
        service_matches=matches,
        contact=contact,
        urgency=urgency,
        specific_requirements=has_specific_requirements(details),
        priority=priority,
        priority_reason=priority_reason,
        automation_signals=signals.automation_signals,
        uncertain_inputs=tuple(name for name in _RULE_INPUTS if name in flagged),
        profile_fingerprint=profile.fingerprint,
    )
