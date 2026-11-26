"""Customer replies: who a reply goes to, what LeadOps keeps for it, and how text a person
writes is checked.

Recipient (choose_recipient). A reply goes where an email client's Reply sends it, so
the result is predictable for the person approving it:
1. the Reply-To address, when the header holds exactly one address; with more than
   one there is no automatic recipient (multiple_reply_to) and the person answers in
   Gmail;
2. otherwise the From address.
The chosen address must be a valid address with an ASCII local part (Gmail drafts to
internationalized local parts are untested) that is not a no-reply, mailer-daemon or
postmaster address; otherwise there is no recipient and the reason is recorded. An
address the customer wrote in the body is never used as the recipient, because anyone
can type any address into an email; when it is valid and differs from the recipient,
the reply carries the flag stated_email_differs so the reviewer sees it.

What is kept (ReplyContext, table reply_contexts). For every enquiry the drafting rules
made eligible for a reply (a reply or a clarification): the Gmail thread, the
Message-ID it answers, the fixed subject ("Re: ..."), the recipient or the reason there
is none, the draft kind, and the drafter's input (the validated customer statements,
required questions and profile facts) so a person's edits can be checked against the
same statements. A model draft that passed every check is stored as version 1 of a
reply action. The text of a draft that failed its checks is never stored; the person
writes the reply instead.

Checks on text a person writes (check_human_text). The model may not state prices,
dates, commitments, links or contact details the customer did not give; a person may.
So for human text only these block: an empty body, a body over the length limit, and
control or invisible characters (they can hide or reorder text). Every other drafting
check is reported as a warning the person must acknowledge before approving; the
acknowledged codes become part of the approved envelope, so the approval covers them.
The check of CRM company names applies to model drafts only (the model never sees CRM
data; a person writing the reply decides what to say).
"""

import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import ValidationError

from leadops.actions import store
from leadops.actions.envelope import (
    ENVELOPE_SCHEMA,
    MAX_REPLY_BODY_LENGTH,
    MAX_REPLY_SUBJECT_LENGTH,
    REPLY_KIND,
    ReplyBasis,
    ReplyDraftAction,
    ReplyPayload,
    ReplySource,
    ReplyTarget,
    draft_key,
)
from leadops.actions.proposals import action_id_for
from leadops.drafting import Draft, DraftOutcome, DraftRequest, validate_draft
from leadops.email_address import InvalidEmailError, parse_email
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import EnquiryResult
from leadops.qualification import message_signals

NoRecipientReason = Literal["multiple_reply_to", "no_reply_address", "unusable_address"]
FALLBACK_SUBJECT = "Re: Your enquiry"
_MESSAGE_ID = re.compile(r"<[^<>\s]{1,994}>")
# Drafting checks that block text a person wrote. Everything else is a warning.
HUMAN_BLOCKS = ("empty_body", "body_too_long", "irregular_characters")
# Drafting checks about the model's structured questions or CRM data; they do not
# apply to free text a person writes.
_NOT_FOR_HUMAN_TEXT = frozenset(
    {
        "body_too_long",
        "question_too_long",
        "too_many_detail_questions",
        "unrequested_topic",
        "question_not_in_body",
        "crm_name",
    }
)


@dataclass(frozen=True)
class Recipient:
    """The reply recipient, or the reason there is none."""

    address: str | None
    source: Literal["reply_to", "sender"] | None
    reason: NoRecipientReason | None = None


def choose_recipient(email: RawEmail) -> Recipient:
    """See the module docstring."""
    if len(email.reply_to) > 1:
        return Recipient(None, None, "multiple_reply_to")
    if email.reply_to:
        candidate, source = email.reply_to[0], "reply_to"
    else:
        candidate, source = email.from_address, "sender"
    candidate = candidate.strip()
    # The same no-reply and daemon rules the qualification uses for the sender.
    probe = email.model_copy(update={"from_address": candidate, "automation_headers": {}})
    status = message_signals(probe).sender_status
    if status == "no_reply":
        return Recipient(None, None, "no_reply_address")
    try:
        address = parse_email(candidate)
    except InvalidEmailError:
        return Recipient(None, None, "unusable_address")
    if status != "valid" or address.requires_smtputf8 or len(address.normalized) > 254:
        return Recipient(None, None, "unusable_address")
    return Recipient(address.normalized, source)  # type: ignore[arg-type]


def reply_subject(subject: str) -> str:
    """ "Re: " and the original subject on one line; the fallback when that cannot be
    used as written (empty, too long, or holding invisible characters)."""
    line = " ".join(subject.split())
    if not line.casefold().startswith("re:"):
        line = f"Re: {line}" if line else ""
    if (
        not line
        or len(line) > MAX_REPLY_SUBJECT_LENGTH
        or any(unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} for char in line)
    ):
        return FALLBACK_SUBJECT
    return unicodedata.normalize("NFC", line)


def in_reply_to(message_id: str | None) -> str | None:
    value = (message_id or "").strip()
    return value if _MESSAGE_ID.fullmatch(value) else None


@dataclass(frozen=True)
class ReplyContext:
    enquiry_id: str
    thread_id: str
    in_reply_to: str | None
    subject: str
    recipient: str | None
    recipient_source: Literal["reply_to", "sender"] | None
    no_recipient_reason: NoRecipientReason | None
    stated_email_differs: bool
    draft_kind: Literal["reply", "clarification"]
    draft_request: str
    ai_draft_status: Literal["ok", "blocked"]
    ai_block_reason: str | None
    ai_violations: tuple[str, ...]
    created_at: str

    def request(self) -> DraftRequest:
        return DraftRequest.model_validate_json(self.draft_request)


@dataclass(frozen=True)
class ReplyPlan:
    context: ReplyContext
    # Version 1 of the reply action, when the model's draft passed every check and the
    # reply has a recipient.
    action: ReplyDraftAction | None


def build_reply_plan(result: EnquiryResult, email: RawEmail, *, now: datetime) -> ReplyPlan | None:
    """The reply LeadOps prepares for a processed enquiry, or None when the drafting
    rules made it ineligible (not a lead, manual review, no contact, blocked
    extraction). Pure: no I/O."""
    drafting, request = result.drafting, result.draft_request
    if email.gmail_id != result.gmail_id:
        raise ValueError("the processed result belongs to another message")
    if not isinstance(drafting, DraftOutcome) or request is None:
        return None
    recipient = choose_recipient(email)
    ai_ok = drafting.status == "ok" and drafting.draft is not None
    context = ReplyContext(
        enquiry_id=email.gmail_id,
        thread_id=email.thread_id,
        in_reply_to=in_reply_to(email.rfc_message_id),
        subject=reply_subject(email.subject),
        recipient=recipient.address,
        recipient_source=recipient.source,
        no_recipient_reason=recipient.reason,
        stated_email_differs=_stated_email_differs(result, recipient),
        draft_kind=drafting.kind,
        draft_request=request.model_dump_json(),
        ai_draft_status="ok" if ai_ok else "blocked",
        ai_block_reason=None if ai_ok else drafting.block_reason,
        ai_violations=tuple(drafting.violations),
        created_at=store.timestamp(now),
    )
    action = None
    if ai_ok and recipient.address is not None:
        try:
            action = reply_envelope(context, drafting.draft.body, source="ai", version=1)  # type: ignore[union-attr]
        except ValidationError:
            # Text the envelope cannot hold (for example a line break as \r) is treated
            # like a failed check: not stored, and the person writes the reply.
            context = _replace(context, ai_draft_status="blocked", ai_block_reason="unstorable")
    return ReplyPlan(context, action)


def _replace(context: ReplyContext, **changes: Any) -> ReplyContext:
    return ReplyContext(**{**context.__dict__, **changes})


def _stated_email_differs(result: EnquiryResult, recipient: Recipient) -> bool:
    details = result.extraction.result.details if result.extraction.result else None
    if details is None or not details.email or recipient.address is None:
        return False
    try:
        stated = parse_email(details.email)
        chosen = parse_email(recipient.address)
    except InvalidEmailError:
        return False
    return stated.identity != chosen.identity


def reply_envelope(
    context: ReplyContext,
    body: str,
    *,
    source: ReplySource,
    version: int,
    warnings: tuple[str, ...] = (),
) -> ReplyDraftAction:
    """A reply version built from the stored context: recipient, subject and thread are
    always the context's, so an edit can change only the body."""
    if context.recipient is None or context.recipient_source is None:
        raise ValueError("this reply has no recipient")
    action_id = action_id_for(context.enquiry_id, REPLY_KIND)
    return ReplyDraftAction(
        schema_version=ENVELOPE_SCHEMA,
        action_id=action_id,
        version=version,
        enquiry_id=context.enquiry_id,
        kind=REPLY_KIND,
        target=ReplyTarget(
            thread_id=context.thread_id,
            in_reply_to=context.in_reply_to,
            key=draft_key(action_id),
        ),
        payload=ReplyPayload(to=context.recipient, subject=context.subject, body=body),
        basis=ReplyBasis(
            source=source,
            draft_kind=context.draft_kind,
            recipient_source=context.recipient_source,
            warnings=tuple(sorted(set(warnings))),
        ),
        review_flags=("stated_email_differs",) if context.stated_email_differs else (),
    )


# --- Storage -------------------------------------------------------------------------

_COLUMNS = (
    "enquiry_id, thread_id, in_reply_to, subject, recipient, recipient_source, "
    "no_recipient_reason, stated_email_differs, draft_kind, draft_request, "
    "ai_draft_status, ai_block_reason, ai_violations, created_at"
)


def store_reply_plan(
    conn: sqlite3.Connection, plan: ReplyPlan, *, actor: str, now: datetime
) -> int | None:
    """Store the context and, if there is one, version 1 of the reply action. Storing
    the same plan again changes nothing. Returns the action's row ID when it was created."""
    c = plan.context
    with store.transaction(conn):
        conn.execute(
            f"INSERT OR IGNORE INTO reply_contexts ({_COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                c.enquiry_id,
                c.thread_id,
                c.in_reply_to,
                c.subject,
                c.recipient,
                c.recipient_source,
                c.no_recipient_reason,
                int(c.stated_email_differs),
                c.draft_kind,
                c.draft_request,
                c.ai_draft_status,
                c.ai_block_reason,
                json.dumps(list(c.ai_violations)),
                c.created_at,
            ),
        )
        if plan.action is None:
            return None
        exists = conn.execute(
            "SELECT 1 FROM actions WHERE action_id = ?", (str(plan.action.action_id),)
        ).fetchone()
        if exists:
            return None
        return store.insert_proposal(conn, plan.action, actor=actor, now=now)


def get_reply_context(conn: sqlite3.Connection, enquiry_id: str) -> ReplyContext | None:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM reply_contexts WHERE enquiry_id = ?", (enquiry_id,)
    ).fetchone()
    return None if row is None else _context(row)


def reply_contexts(conn: sqlite3.Connection, enquiry_ids: list[str]) -> dict[str, ReplyContext]:
    if not enquiry_ids:
        return {}
    placeholders = ", ".join("?" for _ in enquiry_ids)
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM reply_contexts WHERE enquiry_id IN ({placeholders})",
        enquiry_ids,
    ).fetchall()
    return {row[0]: _context(row) for row in rows}


def _context(row: tuple[Any, ...]) -> ReplyContext:
    values = list(row)
    values[7] = bool(values[7])
    values[12] = tuple(json.loads(values[12]))
    return ReplyContext(*values)


# --- Checks on text a person writes ----------------------------------------------------


@dataclass(frozen=True)
class HumanCheck:
    """blocks stop the text from being stored; warnings must be acknowledged."""

    body: str
    blocks: tuple[str, ...]
    warnings: tuple[str, ...]


def normalize_body(body: str) -> str:
    """Line breaks as \\n, trailing spaces removed from each line, no leading or
    trailing blank lines: the form stored and hashed."""
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


def check_human_text(body: str, request: DraftRequest) -> HumanCheck:
    """See the module docstring. The drafting checks run unchanged; only the split
    between blocking and warning differs for a person's text."""
    text = unicodedata.normalize("NFC", normalize_body(body))
    found = set(validate_draft(Draft(body=text, questions=()), request))
    blocks = {code for code in found if code in HUMAN_BLOCKS and code != "body_too_long"}
    if len(text) > MAX_REPLY_BODY_LENGTH:
        blocks.add("body_too_long")
    if any(
        char != "\n" and unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} for char in text
    ):
        blocks.add("irregular_characters")
    warnings = sorted(found - _NOT_FOR_HUMAN_TEXT - blocks - set(HUMAN_BLOCKS))
    order = list(HUMAN_BLOCKS)
    return HumanCheck(text, tuple(sorted(blocks, key=order.index)), tuple(warnings))
