"""Authorization of proposed actions: recording human decisions and verifying grants.

AuthorizationService is the one entry point for every approval interface (the CLI and
the dashboard). It shows a reviewer the exact stored canonical envelope and its hash,
and records grant, deny and revoke decisions bound to that hash. verify_grant is the
read-only check used by the execution layer; it needs no service, settings or
interface, so execution depends only on authorization rows in the database.

Only human authorizations exist. The schema accepts authorizer_type 'human' only, and
verify_grant and the store's claim and consume steps accept only the types in
ENABLED_AUTHORIZER_TYPES. A future policy authorizer would add its own recording
function and its type to those two places; the write tools, idempotency,
reconciliation and audit logic would not change.

Before any decision or verification, the stored row is checked for integrity: the
canonical text must parse as a canonical envelope, hash to the stored hash, and match
the row's action ID, version, enquiry, kind and idempotency key.
"""

import hashlib
import hmac
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from leadops.actions import store
from leadops.actions.envelope import LeadAction, TaskAction, parse_canonical
from leadops.actions.store import ENABLED_AUTHORIZER_TYPES, ActionRow, Interface, StateConflict
from leadops.config import ApprovalSettings

# The longest an authorization may stay valid; the configured TTL can only shorten it.
MAX_APPROVAL_TTL = timedelta(hours=24)

# Reviewer IDs appear in audit records, so they are short account names, never email
# addresses or free text.
_REVIEWER_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_HASH = re.compile(r"[0-9a-f]{64}")


class AuthorizationError(Exception):
    """An authorization decision or check was refused. code is a fixed reason code."""

    def __init__(self, code: str, row_id: int) -> None:
        super().__init__(f"Authorization refused for action row {row_id}: {code}")
        self.code = code
        self.row_id = row_id


@dataclass(frozen=True)
class Reviewer:
    """The person recording a decision and the interface they used."""

    reviewer_id: str
    interface: Interface

    def __post_init__(self) -> None:
        if not _REVIEWER_ID.fullmatch(self.reviewer_id):
            raise ValueError("reviewer_id must be 1 to 64 letters, digits, '.', '_' or '-'")
        if self.interface not in ("cli", "dashboard"):
            raise ValueError("interface must be cli or dashboard")


@dataclass(frozen=True)
class Grant:
    authorization_id: int
    authorizer_type: str
    authorizer_id: str
    interface: str
    created_at: str
    expires_at: str


@dataclass(frozen=True)
class ReviewItem:
    """What a reviewer is shown: the exact stored text, its hash and the current state."""

    action: ActionRow
    envelope: LeadAction | TaskAction
    grant: Grant | None


def load_verified_action(
    conn: sqlite3.Connection, row_id: int
) -> tuple[ActionRow, LeadAction | TaskAction]:
    try:
        action = store.get_action(conn, row_id)
    except LookupError:
        raise AuthorizationError("not_found", row_id) from None
    try:
        envelope = parse_canonical(action.canonical_payload)
    except ValueError:
        raise AuthorizationError("integrity_failure", row_id) from None
    recomputed = hashlib.sha256(action.canonical_payload.encode("utf-8")).hexdigest()
    if (
        recomputed != action.payload_hash
        or str(envelope.action_id) != action.action_id
        or envelope.version != action.version
        or envelope.enquiry_id != action.enquiry_id
        or envelope.kind != action.kind
        or envelope.target.key != action.idempotency_key
    ):
        raise AuthorizationError("integrity_failure", row_id)
    return action, envelope


def check_presented_hash(action: ActionRow, presented_hash: str) -> None:
    """Refuse (hash_mismatch) unless presented_hash is the full stored hash: 64 lowercase hex."""
    if not _HASH.fullmatch(presented_hash) or not hmac.compare_digest(
        presented_hash, action.payload_hash
    ):
        raise AuthorizationError("hash_mismatch", action.row_id)


def _decisions(conn: sqlite3.Connection, row_id: int) -> list[tuple]:
    return list(
        conn.execute(
            """SELECT authorization_id, decision, authorizer_type, authorizer_id, interface,
                   created_at, expires_at, payload_hash
               FROM authorizations WHERE action_row = ? ORDER BY authorization_id""",
            (row_id,),
        )
    )


def _grant_state(
    conn: sqlite3.Connection, action: ActionRow, now: datetime
) -> tuple[Grant | None, str]:
    """The newest valid grant, or None with the reason the newest grant is not valid.

    Mirrors the store's valid-grant condition used by claim and consume.
    """
    at = store.timestamp(now)
    decisions = _decisions(conn, action.row_id)
    reason = "no_grant"
    for index in range(len(decisions) - 1, -1, -1):
        (authorization_id, decision, kind, authorizer_id, interface, created, expires, digest) = (
            decisions[index]
        )
        if decision != "grant":
            continue
        later = [row[1] for row in decisions[index + 1 :] if row[1] in ("deny", "revoke")]
        if digest != action.payload_hash:
            candidate = "hash_mismatch"
        elif kind not in ENABLED_AUTHORIZER_TYPES:
            candidate = "authorizer_type_disabled"
        elif later:
            candidate = "revoked" if "revoke" in later else "denied"
        elif expires <= at:
            candidate = "expired"
        else:
            return Grant(authorization_id, kind, authorizer_id, interface, created, expires), ""
        if reason == "no_grant":
            reason = candidate
    if reason == "no_grant" and any(row[1] == "deny" for row in decisions):
        reason = "denied"
    return None, reason


def verify_grant(
    conn: sqlite3.Connection, row_id: int, presented_hash: str, *, now: datetime
) -> Grant:
    """Read-only check that an action holds a valid authorization for this exact hash.

    Works on a read-only connection. Raises AuthorizationError with one of:
    not_found, integrity_failure, hash_mismatch, no_grant, denied, revoked, expired,
    authorizer_type_disabled.
    """
    action, _ = load_verified_action(conn, row_id)
    check_presented_hash(action, presented_hash)
    grant, reason = _grant_state(conn, action, now)
    if grant is None:
        raise AuthorizationError(reason, row_id)
    return grant


class AuthorizationService:
    """Records human decisions. The only way any interface grants, denies or revokes."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        ttl: timedelta,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not timedelta(0) < ttl <= MAX_APPROVAL_TTL:
            raise ValueError("ttl must be positive and at most 24 hours")
        self._conn = conn
        self._ttl = ttl
        self._clock = clock

    @classmethod
    def from_settings(
        cls, conn: sqlite3.Connection, settings: ApprovalSettings
    ) -> "AuthorizationService":
        return cls(conn, ttl=timedelta(hours=settings.approval_ttl_hours))

    def review(self, row_id: int) -> ReviewItem:
        """The exact stored envelope and hash to show before a decision."""
        action, envelope = load_verified_action(self._conn, row_id)
        grant, _ = _grant_state(self._conn, action, self._clock())
        return ReviewItem(action, envelope, grant)

    def grant(self, row_id: int, shown_hash: str, reviewer: Reviewer) -> Grant:
        """Authorize the version whose hash the reviewer was shown.

        Allowed for proposed and expired actions, and for retry_allowed actions without
        a valid grant (a fresh grant after expiry).
        """
        now = self._clock()
        action, _ = load_verified_action(self._conn, row_id)
        check_presented_hash(action, shown_hash)
        if action.status == "retry_allowed" and _grant_state(self._conn, action, now)[0]:
            raise AuthorizationError("already_granted", row_id)
        try:
            store.grant(
                self._conn,
                row_id,
                shown_hash,
                authorizer_id=reviewer.reviewer_id,
                interface=reviewer.interface,
                now=now,
                ttl=self._ttl,
            )
        except StateConflict:
            raise AuthorizationError("wrong_status", row_id) from None
        grant, reason = _grant_state(self._conn, action, now)
        if grant is None:
            raise AuthorizationError(reason, row_id)
        return grant

    def deny(self, row_id: int, shown_hash: str, reviewer: Reviewer) -> None:
        """Reject a proposed action."""
        self._record(store.deny, row_id, shown_hash, reviewer)

    def revoke(self, row_id: int, shown_hash: str, reviewer: Reviewer) -> None:
        """Withdraw authorization from an approved, expired or retry_allowed action.

        An action that is executing cannot be revoked: its attempt may already have
        reached Salesforce.
        """
        self._record(store.revoke, row_id, shown_hash, reviewer)

    def _record(
        self,
        decide: Callable[..., int],
        row_id: int,
        shown_hash: str,
        reviewer: Reviewer,
    ) -> None:
        action, _ = load_verified_action(self._conn, row_id)
        check_presented_hash(action, shown_hash)
        try:
            decide(
                self._conn,
                row_id,
                shown_hash,
                authorizer_id=reviewer.reviewer_id,
                interface=reviewer.interface,
                now=self._clock(),
            )
        except StateConflict:
            raise AuthorizationError("wrong_status", row_id) from None
