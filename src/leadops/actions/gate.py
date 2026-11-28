"""Execution gate for CRM writes, run inside the write-mode CRM server.

Every write tool call goes through Gate.execute, in this order:
1. Verify, on a read-only connection, without touching Salesforce: the execution
   exists and its claim token matches; it is neither consumed nor voided; the stored
   canonical envelope passes the integrity check; the action kind matches the tool;
   the action is executing this very attempt; the presented hash equals the stored
   hash; a valid human grant exists; the action is still eligible (re-checked here,
   not assumed from envelope validation); and the Salesforce key field is a unique
   External ID. Any failure returns status "refused" and consumes nothing.
2. Consume the execution with one compare-and-set on the restricted connection
   before any external call. Only one call per attempt can pass; every other call is refused.
3. Revalidate CRM state as close to the write as possible: no record already holds
   the key; for a Lead, the recorded searches still find nothing; for a Task,
   the target resolves to exactly one record and the recorded searches still find
   exactly the expected records. A failed check returns "not_sent".
4. Create the record from the stored, authorized envelope only. The tool receives
   no field values, so the caller cannot replace any.
5. Record the outcome once on the execution row and return it.

Results carry fixed codes only: never Salesforce messages, field values or customer
text. Timeouts, transport errors and uncertain responses become "unknown" and are
never retried here. DUPLICATE_VALUE is a rejected create ("failed"), not a success:
the executor reconciles against the record that holds the key.
"""

import hmac
import logging
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from leadops.actions import store
from leadops.actions.authorization import AuthorizationError, load_verified_action, verify_grant
from leadops.actions.envelope import (
    Envelope,
    LeadAction,
    LeadRef,
    RecordRef,
    TaskAction,
    lead_key,
    task_key,
)
from leadops.email_address import InvalidEmailError, parse_email
from leadops.integrations.salesforce_adapter import (
    KeyFieldStatus,
    SalesforceWriteFailed,
    SalesforceWriteUncertain,
    WritableObject,
    escape_soql_string,
)

logger = logging.getLogger(__name__)

ActionKind = Literal["crm.create_lead", "crm.create_followup_task"]
ExecutionStatus = Literal["refused", "not_sent", "succeeded", "failed", "unknown"]
ReconcileStatus = Literal["refused", "absent", "match", "differs", "multiple"]

SOBJECTS: dict[str, WritableObject] = {
    "crm.create_lead": "Lead",
    "crm.create_followup_task": "Task",
}
_RECONCILABLE = ("executing", "outcome_unknown", "failed")
_CODE = re.compile(r"[A-Za-z0-9_]{1,64}")
_EXECUTION_ID = re.compile(r"[0-9a-f]{32}")
_HASH = re.compile(r"[0-9a-f]{64}")
_MAX_TOKEN_LENGTH = 128


class ExecutionResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: ExecutionStatus
    code: str | None = None
    record_id: str | None = None


class ReconcileResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: ReconcileStatus
    code: str | None = None
    record_id: str | None = None


class Match(Protocol):
    record_id: str


class CrmWriter(Protocol):
    def query(self, soql: str) -> list[dict[str, Any]]: ...

    def key_field_status(self, sobject: WritableObject) -> KeyFieldStatus: ...

    def find_by_key(self, sobject: WritableObject, key: str) -> list[dict[str, Any]]: ...

    def create_record(
        self,
        sobject: WritableObject,
        fields: Mapping[str, str],
        *,
        allow_duplicate_save: bool = False,
    ) -> str: ...


# Runs one search_crm criterion through the same code as the read tool.
Search = Callable[[str, str], list[Match]]


def sanitized(code: str | None) -> str:
    """A Salesforce error code if it looks like one, otherwise UNKNOWN."""
    return code if code and _CODE.fullmatch(code) else "UNKNOWN"


class ExecutionRefused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


_Refused = ExecutionRefused


class _NotSent(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def eligibility_problem(
    conn: sqlite3.Connection, action: store.ActionRow, envelope: LeadAction | TaskAction
) -> str | None:
    """Business eligibility re-checked at execution time; None when eligible.

    Lead: only a no_match basis with at least one search and no candidates, and the
    key derived from the enquiry. Task: the key derived from the action; a task for a
    new Lead must refer to this enquiry's Lead and depend on its Lead action, which
    must have succeeded; a task for an existing record needs an exact_match basis that
    lists that record.
    """
    basis = envelope.basis
    if isinstance(envelope, LeadAction):
        if basis.duplicate_status != "no_match" or basis.candidate_ids or not basis.searches:
            return "ineligible_basis"
        if envelope.target.key != lead_key(envelope.enquiry_id):
            return "ineligible_key"
        payload = envelope.payload
        if not (payload.company and payload.last_name and payload.email):
            return "ineligible_payload"
        return None
    if envelope.target.key != task_key(envelope.action_id):
        return "ineligible_key"
    if "name_split_suggested" in envelope.review_flags:
        return "ineligible_payload"
    who = envelope.payload.who
    if isinstance(who, LeadRef):
        if basis.duplicate_status != "no_match" or who.lead_key != lead_key(envelope.enquiry_id):
            return "ineligible_target"
        if action.depends_on is None:
            return "dependency_not_met"
        dependency = store.get_action(conn, action.depends_on)
        if (
            dependency.kind != "crm.create_lead"
            or dependency.status != "succeeded"
            or dependency.enquiry_id != action.enquiry_id
            or dependency.idempotency_key != who.lead_key
        ):
            return "dependency_not_met"
        return None
    if basis.duplicate_status != "exact_match" or who.record_id not in basis.candidate_ids:
        return "ineligible_target"
    return None


def lead_fields(envelope: LeadAction) -> dict[str, str]:
    payload = envelope.payload
    fields = {
        "LastName": payload.last_name,
        "Company": payload.company,
        "Email": payload.email,
        "LeadSource": payload.lead_source,
        "Status": payload.status,
        "LeadOps_Key__c": envelope.target.key,
    }
    if payload.first_name is not None:
        fields["FirstName"] = payload.first_name
    return fields


def task_fields(envelope: TaskAction, who_id: str) -> dict[str, str]:
    payload = envelope.payload
    return {
        "WhoId": who_id,
        "Subject": payload.subject,
        "Priority": payload.priority,
        "Status": payload.status,
        "LeadOps_Action_Key__c": envelope.target.key,
    }


def verify_execution(
    readonly: sqlite3.Connection,
    kind: str,
    execution_id: str,
    claim_token: str,
    presented_hash: str,
    now: datetime,
) -> tuple[store.ActionRow, Envelope]:
    """The checks every write tool makes on a read-only connection before it consumes
    an execution: the execution exists and its claim token matches; it is neither voided
    nor consumed; the stored envelope passes the integrity check; the action kind matches
    the tool; the action is executing this very attempt; the presented hash is the
    stored hash and a valid human grant exists for it. Raises ExecutionRefused with a
    fixed code; touches nothing outside the database. Shared by the CRM and mail gates."""
    row = readonly.execute(
        """SELECT action_row, attempt, claim_token_sha256, consumed_at, voided_at
           FROM executions WHERE execution_id = ?""",
        (execution_id,),
    ).fetchone()
    if row is None:
        raise ExecutionRefused("unknown_execution")
    action_row, attempt, token_digest, consumed_at, voided_at = row
    if not hmac.compare_digest(store.token_hash(claim_token), token_digest):
        raise ExecutionRefused("invalid_claim")
    if voided_at is not None:
        raise ExecutionRefused("voided")
    if consumed_at is not None:
        raise ExecutionRefused("already_consumed")
    try:
        action, envelope = load_verified_action(readonly, action_row)
        if action.kind != kind:
            raise ExecutionRefused("kind_mismatch")
        if action.status != "executing":
            raise ExecutionRefused("not_executing")
        if action.attempts != attempt:
            raise ExecutionRefused("stale_attempt")
        verify_grant(readonly, action_row, presented_hash, now=now)
    except AuthorizationError as exc:
        raise ExecutionRefused(exc.code) from None
    return action, envelope


def valid_hash(presented_hash: str) -> bool:
    return bool(_HASH.fullmatch(presented_hash))


def valid_arguments(execution_id: str, claim_token: str, presented_hash: str) -> bool:
    return bool(
        _EXECUTION_ID.fullmatch(execution_id)
        and _HASH.fullmatch(presented_hash)
        and 0 < len(claim_token) <= _MAX_TOKEN_LENGTH
    )


@dataclass
class Gate:
    readonly: sqlite3.Connection
    consumer: sqlite3.Connection
    crm: Callable[[], CrmWriter]
    search: Search
    clock: Callable[[], datetime]

    def execute(
        self, kind: ActionKind, execution_id: str, claim_token: str, presented_hash: str
    ) -> ExecutionResult:
        try:
            result = self._execute(kind, execution_id, claim_token, presented_hash)
        except _Refused as refused:
            result = ExecutionResult(status="refused", code=refused.code)
        logger.info(
            "CRM write %s: status=%s code=%s", SOBJECTS.get(kind), result.status, result.code
        )
        return result

    def _execute(
        self, kind: ActionKind, execution_id: str, claim_token: str, presented_hash: str
    ) -> ExecutionResult:
        if (
            not _EXECUTION_ID.fullmatch(execution_id)
            or not _HASH.fullmatch(presented_hash)
            or not 0 < len(claim_token) <= _MAX_TOKEN_LENGTH
        ):
            raise _Refused("invalid_arguments")
        now = self.clock()
        action, envelope = self._verify(kind, execution_id, claim_token, presented_hash, now)
        sobject = SOBJECTS[kind]
        self._require_unique_key(sobject)

        if not store.consume(self.consumer, execution_id, claim_token, now=self.clock()):
            raise _Refused("consume_refused")

        try:
            fields = self._revalidate(envelope)
        except _NotSent as not_sent:
            return self._finish(execution_id, "not_sent", not_sent.code)

        allow = isinstance(envelope, LeadAction) and envelope.payload.allow_duplicate_save
        try:
            record_id = self.crm().create_record(sobject, fields, allow_duplicate_save=allow)
        except SalesforceWriteFailed as exc:
            return self._finish(execution_id, "failed", sanitized(exc.error_code))
        except SalesforceWriteUncertain as exc:
            return self._finish(execution_id, "unknown", sanitized(exc.error_code))
        except ValueError:
            # Raised by the adapter's field checks before anything is sent.
            return self._finish(execution_id, "not_sent", "invalid_fields")
        except Exception as exc:
            logger.warning("CRM write raised %s", type(exc).__name__)
            return self._finish(execution_id, "unknown", "unexpected_error")
        return self._finish(execution_id, "succeeded", None, record_id)

    def _verify(
        self,
        kind: ActionKind,
        execution_id: str,
        claim_token: str,
        presented_hash: str,
        now: datetime,
    ) -> tuple[store.ActionRow, LeadAction | TaskAction]:
        action, envelope = verify_execution(
            self.readonly, kind, execution_id, claim_token, presented_hash, now
        )
        problem = eligibility_problem(self.readonly, action, envelope)  # type: ignore[arg-type]
        if problem:
            raise _Refused(problem)
        return action, envelope  # type: ignore[return-value]

    def _require_unique_key(self, sobject: WritableObject) -> None:
        try:
            unique = self.crm().key_field_status(sobject).enforces_uniqueness
        except Exception as exc:
            logger.warning("CRM key check raised %s", type(exc).__name__)
            raise _Refused("crm_unavailable") from None
        if not unique:
            raise _Refused("key_field_not_unique")

    def _revalidate(self, envelope: LeadAction | TaskAction) -> dict[str, str]:
        sobject = SOBJECTS[envelope.kind]
        try:
            crm = self.crm()
            if crm.find_by_key(sobject, envelope.target.key):
                raise _NotSent("key_exists")
            if isinstance(envelope, LeadAction):
                if self._found(envelope):
                    raise _NotSent("crm_changed")
                return lead_fields(envelope)
            who_id = self._resolve_who(crm, envelope)
            found = self._found(envelope)
            if isinstance(envelope.payload.who, LeadRef):
                # The searches may or may not see the Lead just created; anything else
                # they find appeared after approval.
                changed = not found <= {who_id}
            else:
                # The matched records must be exactly those the reviewer saw.
                changed = found != set(envelope.basis.candidate_ids)
            if changed:
                raise _NotSent("crm_changed")
            return task_fields(envelope, who_id)
        except _NotSent:
            raise
        except Exception as exc:
            logger.warning("CRM revalidation raised %s", type(exc).__name__)
            raise _NotSent("revalidation_failed") from None

    def _found(self, envelope: LeadAction | TaskAction) -> set[str]:
        found: set[str] = set()
        for search in envelope.basis.searches:
            found.update(match.record_id for match in self.search(search.criterion, search.value))
        return found

    def _resolve_who(self, crm: CrmWriter, envelope: TaskAction) -> str:
        who = envelope.payload.who
        if isinstance(who, LeadRef):
            leads = crm.find_by_key("Lead", who.lead_key)
            if len(leads) != 1:
                raise _NotSent("target_missing" if not leads else "target_ambiguous")
            return leads[0]["Id"]
        return _existing_person(crm, who)

    def _finish(
        self,
        execution_id: str,
        status: Literal["not_sent", "succeeded", "failed", "unknown"],
        code: str | None,
        record_id: str | None = None,
    ) -> ExecutionResult:
        store.record_outcome(
            self.consumer,
            execution_id,
            status,
            now=self.clock(),
            sf_record_id=record_id,
            sf_error_code=code,
        )
        return ExecutionResult(status=status, code=code, record_id=record_id)

    def reconcile(self, action_row: int, presented_hash: str) -> ReconcileResult:
        """Read-only check of what Salesforce holds under the action's key, before any retry.

        absent: no record; match: one record equal to the approved payload; differs:
        one record that is not; multiple: more than one. Never writes and consumes
        nothing.
        """
        try:
            result = self._reconcile(action_row, presented_hash)
        except _Refused as refused:
            result = ReconcileResult(status="refused", code=refused.code)
        logger.info("CRM reconcile: status=%s", result.status)
        return result

    def _reconcile(self, action_row: int, presented_hash: str) -> ReconcileResult:
        if not _HASH.fullmatch(presented_hash):
            raise _Refused("invalid_arguments")
        try:
            action, envelope = load_verified_action(self.readonly, action_row)
        except AuthorizationError as exc:
            raise _Refused(exc.code) from None
        if not hmac.compare_digest(presented_hash, action.payload_hash):
            raise _Refused("hash_mismatch")
        if action.status not in _RECONCILABLE:
            raise _Refused("not_reconcilable")
        try:
            return compare_with_salesforce(self.crm(), envelope)
        except Exception as exc:
            logger.warning("CRM reconcile raised %s", type(exc).__name__)
            raise _Refused("crm_unavailable") from None


def compare_with_salesforce(crm: CrmWriter, envelope: LeadAction | TaskAction) -> ReconcileResult:
    """What Salesforce holds under an envelope's key, compared with the approved fields.

    Read-only: absent, multiple, match (one record whose fields all equal the approved
    ones, see field_matches) or differs. Lookup failures raise; they are never reported
    as absent.
    """
    records = crm.find_by_key(SOBJECTS[envelope.kind], envelope.target.key)
    if not records:
        return ReconcileResult(status="absent")
    if len(records) > 1:
        return ReconcileResult(status="multiple")
    record = records[0]
    try:
        expected = expected_fields(crm, envelope)
    except _NotSent as not_sent:
        return ReconcileResult(status="differs", code=not_sent.code, record_id=record["Id"])
    same = all(field_matches(name, value, record.get(name)) for name, value in expected.items())
    if isinstance(envelope, LeadAction) and envelope.payload.first_name is None:
        same = same and record.get("FirstName") is None
    return ReconcileResult(status="match" if same else "differs", record_id=record["Id"])


def field_matches(name: str, approved: str, stored: Any) -> bool:
    """Whether a stored Salesforce value equals the approved one.

    Every field is compared exactly, except Email: Salesforce stores an internationalized
    domain in its IDNA ASCII form (xn--...), so Email is compared as an address (see
    emails_equivalent).
    """
    if name == "Email":
        return emails_equivalent(approved, stored)
    return stored == approved


def emails_equivalent(approved: str, stored: Any) -> bool:
    """Whether two values are the same email address.

    Compared by address identity: the local part exactly (after NFC, letter case kept),
    the domain in IDNA ASCII form, so a Unicode domain equals its xn-- form and domain
    letter case does not matter. A value that is not a plain, valid address on either
    side (including surrounding whitespace) is never equivalent.
    """
    if not isinstance(approved, str) or not isinstance(stored, str):
        return False
    try:
        return parse_email(approved).identity == parse_email(stored).identity
    except InvalidEmailError:
        return False


def expected_fields(crm: CrmWriter, envelope: LeadAction | TaskAction) -> dict[str, str]:
    """The Salesforce fields an approved envelope writes, with a new Lead's ID resolved."""
    if isinstance(envelope, LeadAction):
        return lead_fields(envelope)
    who = envelope.payload.who
    if isinstance(who, LeadRef):
        leads = crm.find_by_key("Lead", who.lead_key)
        if len(leads) != 1:
            raise _NotSent("target_missing" if not leads else "target_ambiguous")
        return task_fields(envelope, leads[0]["Id"])
    return task_fields(envelope, who.record_id)


def _existing_person(crm: CrmWriter, who: RecordRef) -> str:
    sobject = "Lead" if who.record_id.startswith("00Q") else "Contact"
    condition = " AND IsConverted = false" if sobject == "Lead" else ""
    soql = f"SELECT Id FROM {sobject} WHERE Id = '{escape_soql_string(who.record_id)}'{condition}"
    if len(crm.query(soql)) != 1:
        raise _NotSent("target_missing")
    return who.record_id
