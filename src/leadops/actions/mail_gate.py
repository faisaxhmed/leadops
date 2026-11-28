"""Execution gate for reply drafts, run inside the write-mode mail server.

The same approval enforcement as CRM writes (leadops.actions.gate), with Gmail as the
target. Every create_reply_draft call goes through MailGate.execute, in this order:
1. Verify, on a read-only connection and without touching Gmail (verify_execution):
   the execution exists and its claim token matches; it is neither consumed nor voided;
   the stored envelope passes the integrity check; it is a reply action executing this
   very attempt; the presented hash is the stored hash and a valid human grant exists.
   Any failure is "refused" and consumes nothing.
2. Consume the execution with one compare-and-set before any Gmail call, so only one
   call per attempt can pass.
3. Revalidate in Gmail: the message being answered still exists, and no LeadOps draft
   with this action's key is already in the thread (idempotency: Gmail has no unique
   key, so the key header is looked up before every create). A message that is gone is
   not_sent / message_missing (a person reviews it); an existing draft is not_sent /
   draft_exists, which the executor treats like a taken key and reconciles. A lookup
   that cannot be completed is not_sent / gmail_unavailable.
4. Create the draft from the stored, authorized envelope only; the tool receives no
   text, so the caller cannot replace any.
5. Record the outcome once and return it. A Gmail refusal is failed; a timeout,
   connection loss or server error is unknown and is reconciled before any retry.

Nothing here sends email: the writer has no send method (leadops.integrations.gmail_drafts).
"""

import hmac
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from leadops.actions import store
from leadops.actions.authorization import AuthorizationError, load_verified_action
from leadops.actions.envelope import REPLY_KIND, ReplyDraftAction
from leadops.actions.gate import (
    ExecutionRefused,
    ExecutionResult,
    ReconcileResult,
    valid_arguments,
    valid_hash,
    verify_execution,
)
from leadops.integrations.gmail_drafts import (
    DraftCopy,
    GmailDraftFailed,
    GmailDraftUncertain,
    GmailUnavailable,
    matches,
    raw_message,
)

logger = logging.getLogger(__name__)

_RECONCILABLE = ("executing", "outcome_unknown", "failed")


class DraftWriter(Protocol):
    def message_exists(self, message_id: str) -> bool: ...

    def drafts_with_key(self, thread_id: str, key: str) -> list[DraftCopy]: ...

    def create_draft(self, raw: str, thread_id: str) -> str: ...


class _NotSent(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class MailGate:
    readonly: sqlite3.Connection
    consumer: sqlite3.Connection
    gmail: Callable[[], DraftWriter]
    clock: Callable[[], datetime]

    def execute(self, execution_id: str, claim_token: str, presented_hash: str) -> ExecutionResult:
        try:
            result = self._execute(execution_id, claim_token, presented_hash)
        except ExecutionRefused as refused:
            result = ExecutionResult(status="refused", code=refused.code)
        logger.info("Reply draft: status=%s code=%s", result.status, result.code)
        return result

    def _execute(self, execution_id: str, claim_token: str, presented_hash: str) -> ExecutionResult:
        if not valid_arguments(execution_id, claim_token, presented_hash):
            raise ExecutionRefused("invalid_arguments")
        _, envelope = verify_execution(
            self.readonly, REPLY_KIND, execution_id, claim_token, presented_hash, self.clock()
        )
        assert isinstance(envelope, ReplyDraftAction)

        if not store.consume(self.consumer, execution_id, claim_token, now=self.clock()):
            raise ExecutionRefused("consume_refused")

        try:
            self._revalidate(envelope)
        except _NotSent as not_sent:
            return self._finish(execution_id, "not_sent", not_sent.code)

        try:
            draft_id = self.gmail().create_draft(raw_message(envelope), envelope.target.thread_id)
        except GmailDraftFailed as exc:
            return self._finish(execution_id, "failed", exc.code)
        except GmailDraftUncertain as exc:
            return self._finish(execution_id, "unknown", exc.code)
        except Exception as exc:
            logger.warning("Reply draft create raised %s", type(exc).__name__)
            return self._finish(execution_id, "unknown", "unexpected_error")
        return self._finish(execution_id, "succeeded", None, draft_id)

    def _revalidate(self, envelope: ReplyDraftAction) -> None:
        try:
            gmail = self.gmail()
            if not gmail.message_exists(envelope.enquiry_id):
                raise _NotSent("message_missing")
            if gmail.drafts_with_key(envelope.target.thread_id, envelope.target.key):
                raise _NotSent("draft_exists")
        except _NotSent:
            raise
        except Exception as exc:
            logger.warning("Reply draft revalidation raised %s", type(exc).__name__)
            raise _NotSent("gmail_unavailable") from None

    def _finish(
        self,
        execution_id: str,
        status: Literal["not_sent", "succeeded", "failed", "unknown"],
        code: str | None,
        draft_id: str | None = None,
    ) -> ExecutionResult:
        store.record_outcome(
            self.consumer,
            execution_id,
            status,
            now=self.clock(),
            sf_record_id=draft_id,
            sf_error_code=code,
        )
        return ExecutionResult(status=status, code=code, record_id=draft_id)

    def reconcile(self, action_row: int, presented_hash: str) -> ReconcileResult:
        """Read-only: which LeadOps drafts with this action's key the thread holds.

        absent (none), match (one, equal to the approved envelope), differs (one that is
        not) or multiple. A lookup that cannot be completed is refused, never absent.
        """
        try:
            result = self._reconcile(action_row, presented_hash)
        except ExecutionRefused as refused:
            result = ReconcileResult(status="refused", code=refused.code)
        logger.info("Reply draft reconcile: status=%s", result.status)
        return result

    def _reconcile(self, action_row: int, presented_hash: str) -> ReconcileResult:
        if not valid_hash(presented_hash):
            raise ExecutionRefused("invalid_arguments")
        try:
            action, envelope = load_verified_action(self.readonly, action_row)
        except AuthorizationError as exc:
            raise ExecutionRefused(exc.code) from None
        if action.kind != REPLY_KIND or not isinstance(envelope, ReplyDraftAction):
            raise ExecutionRefused("kind_mismatch")
        if not hmac.compare_digest(presented_hash, action.payload_hash):
            raise ExecutionRefused("hash_mismatch")
        if action.status not in _RECONCILABLE:
            raise ExecutionRefused("not_reconcilable")
        try:
            drafts = self.gmail().drafts_with_key(envelope.target.thread_id, envelope.target.key)
        except (GmailUnavailable, Exception) as exc:
            logger.warning("Reply draft reconcile raised %s", type(exc).__name__)
            raise ExecutionRefused("gmail_unavailable") from None
        if not drafts:
            return ReconcileResult(status="absent")
        if len(drafts) > 1:
            return ReconcileResult(status="multiple")
        draft = drafts[0]
        status = "match" if matches(envelope, draft) else "differs"
        return ReconcileResult(status=status, record_id=draft.draft_id)
