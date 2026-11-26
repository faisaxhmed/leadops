"""Action envelopes: the exact content a person authorizes before a write.

An envelope holds everything a write depends on: which action and version it is, the
enquiry it came from, the target, the values to write, what the proposal relied on
(basis) and review flags shown to the reviewer. CRM actions write a Lead or Task to
Salesforce; a reply action saves a Gmail draft and never sends it.

canonical_json() turns an envelope into exactly one text, and payload_hash() is the
SHA-256 of that text in UTF-8. An authorization is bound to that hash, so changing any
value (including the action ID or version) needs a new authorization.

Canonical form: keys sorted, no whitespace between tokens, non-ASCII characters
written as UTF-8 rather than escaped, no floating-point values. Text is normalized to
Unicode NFC before hashing; leading or trailing whitespace and control characters are
rejected rather than silently removed. Unordered collections (basis searches,
candidate record IDs, review flags) are sorted, and duplicates are rejected.

Idempotency keys are lowercase ASCII, because the Salesforce Task key field compares
values case-insensitively and local comparisons must give the same answer.
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    UUID4,
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from leadops.crm.projection import Criterion
from leadops.email_address import InvalidEmailError, parse_email

ENVELOPE_SCHEMA = "leadops.action/1"

MAX_KEY_LENGTH = 64
LEAD_KEY_PREFIX = "gmail:"
TASK_KEY_PREFIX = "task:"
DRAFT_KEY_PREFIX = "draft:"
REPLY_KIND = "mail.create_reply_draft"
# Reply drafts: an address fits an SMTP path; a body has room for a person's edits.
MAX_REPLY_ADDRESS_LENGTH = 254
MAX_REPLY_SUBJECT_LENGTH = 400
MAX_REPLY_BODY_LENGTH = 10_000
# Salesforce field lengths: Lead.FirstName 40, Lead.LastName 80, Lead.Company 255,
# Lead.Email 80, Task.Subject 255.
MAX_EMAIL_LENGTH = 80

_KEY_PATTERN = re.compile(r"[a-z0-9][a-z0-9:_-]*")
_ENQUIRY_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]*")
_MAX_ENQUIRY_ID_LENGTH = MAX_KEY_LENGTH - len(LEAD_KEY_PREFIX)
# Salesforce record IDs in the 18-character form returned by the REST API.
_RECORD_ID_PATTERN = re.compile(r"[A-Za-z0-9]{18}")
_PERSON_PREFIXES = ("00Q", "003")
_ANY_RECORD_PREFIXES = ("00Q", "003", "001")
# Control, format, line and paragraph separator characters.
_FORBIDDEN_CATEGORIES = {"Cc", "Cf", "Zl", "Zp"}
# Gmail thread IDs and RFC 5322 Message-IDs as a reply references them.
_THREAD_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_MESSAGE_ID_PATTERN = re.compile(r"<[^<>\s]{1,994}>")
_CODE_PATTERN = re.compile(r"[a-z][a-z_]{0,63}")


def _text(max_length: int) -> Callable[[str], str]:
    def check(value: str) -> str:
        value = unicodedata.normalize("NFC", value)
        if not value:
            raise ValueError("must not be empty")
        if value != value.strip():
            raise ValueError("must not start or end with whitespace")
        if any(unicodedata.category(char) in _FORBIDDEN_CATEGORIES for char in value):
            raise ValueError("must not contain control characters")
        if len(value) > max_length:
            raise ValueError(f"must be at most {max_length} characters")
        return value

    return check


def _email(value: str) -> str:
    try:
        address = parse_email(value)
    except InvalidEmailError:
        raise ValueError("is not a valid email address") from None
    normalized = unicodedata.normalize("NFC", address.normalized)
    if len(normalized) > MAX_EMAIL_LENGTH:
        raise ValueError(f"must be at most {MAX_EMAIL_LENGTH} characters")
    return normalized


def _body(value: str) -> str:
    """Plain text with line breaks: NFC, nothing invisible, no carriage returns."""
    value = unicodedata.normalize("NFC", value)
    if not value or value != value.strip():
        raise ValueError("must not be empty or start or end with whitespace")
    for char in value:
        if char != "\n" and unicodedata.category(char) in _FORBIDDEN_CATEGORIES:
            raise ValueError("must not contain control or invisible characters")
    if len(value) > MAX_REPLY_BODY_LENGTH:
        raise ValueError(f"must be at most {MAX_REPLY_BODY_LENGTH} characters")
    return value


def _reply_address(value: str) -> str:
    """A valid address whose local part is ASCII: Gmail drafts to internationalized
    local parts are untested, so they are never proposed."""
    try:
        address = parse_email(value)
    except InvalidEmailError:
        raise ValueError("is not a valid email address") from None
    if address.requires_smtputf8:
        raise ValueError("must have an ASCII local part")
    normalized = unicodedata.normalize("NFC", address.normalized)
    if len(normalized) > MAX_REPLY_ADDRESS_LENGTH:
        raise ValueError(f"must be at most {MAX_REPLY_ADDRESS_LENGTH} characters")
    return normalized


def _pattern(pattern: re.Pattern[str], what: str) -> Callable[[str], str]:
    def check(value: str) -> str:
        if not pattern.fullmatch(value):
            raise ValueError(f"is not a valid {what}")
        return value

    return check


def _key(value: str) -> str:
    if len(value) > MAX_KEY_LENGTH or not _KEY_PATTERN.fullmatch(value):
        raise ValueError(
            f"must be 1 to {MAX_KEY_LENGTH} lowercase ASCII letters, digits, ':', '_' or '-'"
        )
    return value


def _enquiry_id(value: str) -> str:
    if len(value) > _MAX_ENQUIRY_ID_LENGTH or not _ENQUIRY_ID_PATTERN.fullmatch(value):
        raise ValueError(
            f"must be 1 to {_MAX_ENQUIRY_ID_LENGTH} lowercase ASCII letters, digits, '_' or '-'"
        )
    return value


def _record_id(prefixes: tuple[str, ...]) -> Callable[[str], str]:
    def check(value: str) -> str:
        if not _RECORD_ID_PATTERN.fullmatch(value) or not value.startswith(prefixes):
            raise ValueError(
                "must be an 18-character Salesforce ID starting with " + " or ".join(prefixes)
            )
        return value

    return check


Key = Annotated[str, AfterValidator(_key)]
EnquiryId = Annotated[str, AfterValidator(_enquiry_id)]
PersonRecordId = Annotated[str, AfterValidator(_record_id(_PERSON_PREFIXES))]
RecordId = Annotated[str, AfterValidator(_record_id(_ANY_RECORD_PREFIXES))]
Email = Annotated[str, AfterValidator(_email)]
DuplicateStatus = Literal["no_match", "exact_match"]
# name_split_suggested: first and last name were split from one name by a rule; the
# reviewer must check the split.
ReviewFlag = Literal["name_split_suggested"]


def lead_key(enquiry_id: str) -> str:
    """The LeadOps_Key__c value for the Lead created from one enquiry."""
    return LEAD_KEY_PREFIX + _enquiry_id(enquiry_id)


def task_key(action_id: UUID) -> str:
    """The LeadOps_Action_Key__c value for a follow-up task, the same for every version."""
    return TASK_KEY_PREFIX + action_id.hex


def draft_key(action_id: UUID) -> str:
    """The X-LeadOps-Action header value of a reply draft. The same for every version,
    so reconciliation finds a draft whichever version created it."""
    return DRAFT_KEY_PREFIX + action_id.hex


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class BasisSearch(_Model):
    """One CRM search the proposal relied on, re-run before the write."""

    criterion: Criterion
    value: Annotated[str, AfterValidator(_text(255))]


class CrmBasis(_Model):
    """The duplicate status and candidates the proposal was based on."""

    duplicate_status: DuplicateStatus
    searches: tuple[BasisSearch, ...] = Field(min_length=1)
    candidate_ids: tuple[RecordId, ...]

    @field_validator("searches")
    @classmethod
    def sort_searches(cls, value: tuple[BasisSearch, ...]) -> tuple[BasisSearch, ...]:
        ordered = tuple(sorted(value, key=lambda search: (search.criterion, search.value)))
        if len(set(ordered)) != len(ordered):
            raise ValueError("must not repeat a search")
        return ordered

    @field_validator("candidate_ids")
    @classmethod
    def sort_candidates(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("must not repeat a record ID")
        return tuple(sorted(value))

    @model_validator(mode="after")
    def check_status(self) -> "CrmBasis":
        if self.duplicate_status == "no_match" and self.candidate_ids:
            raise ValueError("no_match must have no candidates")
        if self.duplicate_status == "exact_match" and not self.candidate_ids:
            raise ValueError("exact_match must have at least one candidate")
        return self


class LeadTarget(_Model):
    sobject: Literal["Lead"]
    key_field: Literal["LeadOps_Key__c"]
    key: Key


class TaskTarget(_Model):
    sobject: Literal["Task"]
    key_field: Literal["LeadOps_Action_Key__c"]
    key: Key


class LeadPayload(_Model):
    first_name: Annotated[str, AfterValidator(_text(40))] | None
    last_name: Annotated[str, AfterValidator(_text(80))]
    company: Annotated[str, AfterValidator(_text(255))]
    email: Email
    lead_source: Annotated[str, AfterValidator(_text(40))]
    status: Annotated[str, AfterValidator(_text(40))]
    # Sent as allowSave in the duplicate rule header; true only by explicit human choice.
    allow_duplicate_save: bool


class LeadRef(_Model):
    """A Lead created by an earlier action, found by its key at execution time."""

    lead_key: Key


class RecordRef(_Model):
    """An existing Lead or Contact."""

    record_id: PersonRecordId


class TaskPayload(_Model):
    who: LeadRef | RecordRef
    subject: Annotated[str, AfterValidator(_text(255))]
    priority: Literal["High", "Normal", "Low"]
    status: Literal["Not Started"]


class _EnvelopeBase(_Model):
    schema_version: Literal["leadops.action/1"]
    action_id: UUID4
    version: int = Field(ge=1, le=1000)
    enquiry_id: EnquiryId
    basis: CrmBasis
    review_flags: tuple[ReviewFlag, ...]

    @field_validator("review_flags")
    @classmethod
    def sort_flags(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("must not repeat a flag")
        return tuple(sorted(value))


class LeadAction(_EnvelopeBase):
    """Create one Lead. Only for an enquiry whose duplicate lookup found no match."""

    kind: Literal["crm.create_lead"]
    target: LeadTarget
    payload: LeadPayload

    @model_validator(mode="after")
    def check_consistency(self) -> "LeadAction":
        if self.target.key != lead_key(self.enquiry_id):
            raise ValueError("target key must be derived from the enquiry ID")
        if self.basis.duplicate_status != "no_match":
            raise ValueError("a Lead may only be created when the duplicate status is no_match")
        return self


class TaskAction(_EnvelopeBase):
    """Create one follow-up Task for a new Lead or an exactly matched Lead or Contact."""

    kind: Literal["crm.create_followup_task"]
    target: TaskTarget
    payload: TaskPayload

    @model_validator(mode="after")
    def check_consistency(self) -> "TaskAction":
        if self.target.key != task_key(self.action_id):
            raise ValueError("target key must be derived from the action ID")
        if "name_split_suggested" in self.review_flags:
            raise ValueError("name_split_suggested applies to Lead actions only")
        who = self.payload.who
        if self.basis.duplicate_status == "no_match":
            if not isinstance(who, LeadRef) or who.lead_key != lead_key(self.enquiry_id):
                raise ValueError("with no_match the task must refer to this enquiry's Lead")
        elif not isinstance(who, RecordRef) or who.record_id not in self.basis.candidate_ids:
            raise ValueError("with exact_match the task must refer to a matched record")
        return self


ReplyAddress = Annotated[str, AfterValidator(_reply_address)]
ThreadId = Annotated[str, AfterValidator(_pattern(_THREAD_ID_PATTERN, "thread ID"))]
MessageId = Annotated[str, AfterValidator(_pattern(_MESSAGE_ID_PATTERN, "Message-ID"))]
Code = Annotated[str, AfterValidator(_pattern(_CODE_PATTERN, "code"))]
ReplySource = Literal["ai", "edited", "manual"]
RecipientSource = Literal["reply_to", "sender"]
DraftKind = Literal["reply", "clarification"]
# stated_email_differs: the customer wrote an address in the email that is not the
# reply recipient; the reviewer decides whether to answer there instead, outside LeadOps.
ReplyFlag = Literal["stated_email_differs"]


class ReplyTarget(_Model):
    """Where the draft goes: the Gmail thread and the message it answers."""

    thread_id: ThreadId
    in_reply_to: MessageId | None
    key: Key


class ReplyPayload(_Model):
    """Exactly what the draft holds. Recipient and subject are fixed by LeadOps; only
    the body may be edited, and every edit is a new version."""

    to: ReplyAddress
    subject: Annotated[str, AfterValidator(_text(MAX_REPLY_SUBJECT_LENGTH))]
    body: Annotated[str, AfterValidator(_body)]


class ReplyBasis(_Model):
    """Who wrote the text and which check warnings the reviewer acknowledged. AI text is
    stored only after passing every check, so it never carries warnings."""

    source: ReplySource
    draft_kind: DraftKind
    recipient_source: RecipientSource
    warnings: tuple[Code, ...]

    @field_validator("warnings")
    @classmethod
    def sort_warnings(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("must not repeat a warning")
        return tuple(sorted(value))

    @model_validator(mode="after")
    def check_source(self) -> "ReplyBasis":
        if self.source == "ai" and self.warnings:
            raise ValueError("AI text is stored only when it passed every check")
        return self


class ReplyDraftAction(_Model):
    """Save one reply as a Gmail draft in the enquiry's thread. Never sends it."""

    schema_version: Literal["leadops.action/1"]
    action_id: UUID4
    version: int = Field(ge=1, le=1000)
    enquiry_id: EnquiryId
    kind: Literal["mail.create_reply_draft"]
    target: ReplyTarget
    payload: ReplyPayload
    basis: ReplyBasis
    review_flags: tuple[ReplyFlag, ...]

    @field_validator("review_flags")
    @classmethod
    def sort_flags(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("must not repeat a flag")
        return tuple(sorted(value))

    @model_validator(mode="after")
    def check_consistency(self) -> "ReplyDraftAction":
        if self.target.key != draft_key(self.action_id):
            raise ValueError("target key must be derived from the action ID")
        return self


Envelope = LeadAction | TaskAction | ReplyDraftAction
ActionEnvelope = Annotated[Envelope, Field(discriminator="kind")]
_ENVELOPE = TypeAdapter(ActionEnvelope)


def canonical_json(envelope: Envelope) -> str:
    """The one canonical text of an envelope; see the module docstring."""
    return json.dumps(
        envelope.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def payload_hash(envelope: Envelope) -> str:
    """SHA-256 of the canonical text in UTF-8, as 64 lowercase hex characters."""
    return hashlib.sha256(canonical_json(envelope).encode("utf-8")).hexdigest()


def parse_canonical(text: str) -> Envelope:
    """Validate stored canonical text and return its envelope.

    Raises ValueError unless the text is a valid envelope written exactly in canonical
    form, so the SHA-256 of the text is always the envelope's payload hash.
    """
    envelope = _ENVELOPE.validate_json(text)
    if canonical_json(envelope) != text:
        raise ValueError("Envelope text is not in canonical form")
    return envelope
