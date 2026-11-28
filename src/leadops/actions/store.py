"""SQLite state for proposed actions, their authorizations and execution attempts.

One database holds four tables:
- actions: one row per action version, with the canonical envelope text, its hash,
  the idempotency key and the current status.
- authorizations: append-only grant, deny and revoke decisions, each bound to the
  payload hash of one action version.
- executions: one row per claimed attempt. The claim token is stored only as its
  SHA-256 hash. consumed_at, voided_at and the outcome are each written once.
- action_events: append-only audit of every status change, written by triggers so a
  transition cannot happen without its event.

Every status change is a compare-and-set: the UPDATE names the status it expects, and
a change of zero rows means another process got there first. A trigger also rejects
any status change that is not in the allowed transition table, whoever issues it.

Two kinds of connection exist besides the normal one:
- open_readonly: for verification inside the CRM server (mode=ro).
- open_consumer: for the CRM server's only writes. An SQLite authorizer allows reads
  of the action tables and updates of the consumption and result columns of
  executions; everything else is refused when the statement is prepared.

Timestamps are UTC text in one fixed format, so text comparison orders them in time.
No customer data is stored outside actions.canonical_payload; events and executions
hold IDs, statuses, codes and timestamps only.
"""

import hashlib
import json
import os
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from leadops.actions.envelope import (
    REPLY_KIND,
    Envelope,
    LeadAction,
    TaskAction,
    canonical_json,
    parse_canonical,
    payload_hash,
)

# An action is attempted at most this many times, including voided claims.
MAX_ATTEMPTS = 3
# The authorizer types an execution may rely on: human approval only.
ENABLED_AUTHORIZER_TYPES: tuple[str, ...] = ("human",)

Status = Literal[
    "proposed",
    "approved",
    "rejected",
    "superseded",
    "expired",
    "executing",
    "succeeded",
    "failed",
    "outcome_unknown",
    "retry_allowed",
    "needs_review",
    "not_sent",
]
Outcome = Literal["succeeded", "failed", "unknown", "not_sent"]
Interface = Literal["cli", "dashboard"]

TRANSITIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("proposed", "approved"),
        ("proposed", "rejected"),
        ("proposed", "superseded"),
        ("approved", "executing"),
        ("approved", "rejected"),
        ("approved", "superseded"),
        ("approved", "expired"),
        ("expired", "approved"),
        ("expired", "rejected"),
        # A claim whose execution was voided before the server consumed it.
        ("executing", "approved"),
        ("executing", "retry_allowed"),
        ("executing", "succeeded"),
        ("executing", "failed"),
        ("executing", "outcome_unknown"),
        ("executing", "needs_review"),
        # Reconciliation by idempotency key, before any retry.
        ("outcome_unknown", "succeeded"),
        ("outcome_unknown", "retry_allowed"),
        ("outcome_unknown", "needs_review"),
        ("failed", "succeeded"),
        ("failed", "retry_allowed"),
        ("failed", "needs_review"),
        ("retry_allowed", "executing"),
        ("retry_allowed", "rejected"),
        # The execution was consumed but the gate sent nothing (revalidation could not
        # be completed). A person decides whether to retry or abandon it.
        ("executing", "not_sent"),
        ("not_sent", "retry_allowed"),
        ("not_sent", "rejected"),
    }
)
# Versions in these states no longer count as the live version of an action, and
# their idempotency key may be used by another live version.
_DEAD_STATUSES = ("superseded", "rejected", "expired")
_DEAD_SQL = ", ".join(f"'{status}'" for status in _DEAD_STATUSES)
_RESULT_STATUSES = frozenset(
    {"succeeded", "failed", "outcome_unknown", "retry_allowed", "needs_review", "not_sent"}
)

_SCHEMA_V1 = f"""
CREATE TABLE actions (
    row_id INTEGER PRIMARY KEY,
    action_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    enquiry_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('crm.create_lead', 'crm.create_followup_task')),
    idempotency_key TEXT NOT NULL,
    canonical_payload TEXT NOT NULL,
    payload_hash TEXT NOT NULL CHECK (length(payload_hash) = 64),
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND {MAX_ATTEMPTS}),
    depends_on INTEGER REFERENCES actions (row_id),
    external_id TEXT,
    error_code TEXT,
    last_actor TEXT NOT NULL CHECK (length(last_actor) BETWEEN 1 AND 120),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (action_id, version)
);
CREATE UNIQUE INDEX actions_one_live_version ON actions (action_id)
    WHERE status NOT IN ({_DEAD_SQL});
CREATE UNIQUE INDEX actions_one_live_key ON actions (idempotency_key)
    WHERE status NOT IN ({_DEAD_SQL});

CREATE TABLE status_transitions (
    from_status TEXT NOT NULL,
    to_status TEXT NOT NULL,
    PRIMARY KEY (from_status, to_status)
) WITHOUT ROWID;

CREATE TRIGGER actions_insert_status BEFORE INSERT ON actions
WHEN NEW.status != 'proposed' OR NEW.attempts != 0
BEGIN SELECT RAISE(ABORT, 'actions start as proposed with no attempts'); END;

CREATE TRIGGER actions_immutable BEFORE UPDATE OF
    action_id, version, enquiry_id, kind, idempotency_key, canonical_payload,
    payload_hash, depends_on, created_at ON actions
BEGIN SELECT RAISE(ABORT, 'action content is immutable'); END;

CREATE TRIGGER actions_transition BEFORE UPDATE OF status ON actions
WHEN NOT EXISTS (
    SELECT 1 FROM status_transitions WHERE from_status = OLD.status AND to_status = NEW.status
)
BEGIN SELECT RAISE(ABORT, 'status transition not allowed'); END;

CREATE TRIGGER actions_no_delete BEFORE DELETE ON actions
BEGIN SELECT RAISE(ABORT, 'actions are never deleted'); END;

CREATE TABLE authorizations (
    authorization_id INTEGER PRIMARY KEY,
    action_row INTEGER NOT NULL REFERENCES actions (row_id),
    payload_hash TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('grant', 'deny', 'revoke')),
    authorizer_type TEXT NOT NULL CHECK (authorizer_type = 'human'),
    authorizer_id TEXT NOT NULL CHECK (length(authorizer_id) BETWEEN 1 AND 100),
    interface TEXT NOT NULL CHECK (interface IN ('cli', 'dashboard')),
    created_at TEXT NOT NULL,
    expires_at TEXT,
    CHECK ((decision = 'grant') = (expires_at IS NOT NULL)),
    CHECK (expires_at IS NULL OR expires_at > created_at)
);

CREATE TRIGGER authorizations_hash BEFORE INSERT ON authorizations
WHEN NEW.payload_hash IS NOT (SELECT payload_hash FROM actions WHERE row_id = NEW.action_row)
BEGIN SELECT RAISE(ABORT, 'authorization hash does not match the action'); END;

CREATE TRIGGER authorizations_no_update BEFORE UPDATE ON authorizations
BEGIN SELECT RAISE(ABORT, 'authorizations are append-only'); END;

CREATE TRIGGER authorizations_no_delete BEFORE DELETE ON authorizations
BEGIN SELECT RAISE(ABORT, 'authorizations are append-only'); END;

CREATE TABLE executions (
    execution_id TEXT PRIMARY KEY,
    action_row INTEGER NOT NULL REFERENCES actions (row_id),
    authorization_id INTEGER NOT NULL REFERENCES authorizations (authorization_id),
    attempt INTEGER NOT NULL CHECK (attempt BETWEEN 1 AND {MAX_ATTEMPTS}),
    claim_token_sha256 TEXT NOT NULL CHECK (length(claim_token_sha256) = 64),
    claimed_at TEXT NOT NULL,
    consumed_at TEXT,
    voided_at TEXT,
    outcome TEXT CHECK (outcome IN ('succeeded', 'failed', 'unknown', 'not_sent')),
    sf_record_id TEXT,
    sf_error_code TEXT,
    recorded_at TEXT,
    UNIQUE (action_row, attempt),
    CHECK (consumed_at IS NULL OR voided_at IS NULL),
    CHECK (outcome IS NULL OR consumed_at IS NOT NULL),
    CHECK ((outcome IS NULL) = (recorded_at IS NULL))
) WITHOUT ROWID;

CREATE TRIGGER executions_insert BEFORE INSERT ON executions
WHEN NEW.consumed_at IS NOT NULL OR NEW.voided_at IS NOT NULL OR NEW.outcome IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'executions start unconsumed'); END;

CREATE TRIGGER executions_immutable BEFORE UPDATE OF
    execution_id, action_row, authorization_id, attempt, claim_token_sha256, claimed_at
    ON executions
BEGIN SELECT RAISE(ABORT, 'execution identity is immutable'); END;

CREATE TRIGGER executions_consume_once BEFORE UPDATE OF consumed_at ON executions
WHEN OLD.consumed_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'execution already consumed'); END;

CREATE TRIGGER executions_void_once BEFORE UPDATE OF voided_at ON executions
WHEN OLD.voided_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'execution already voided'); END;

CREATE TRIGGER executions_outcome_once BEFORE UPDATE OF
    outcome, sf_record_id, sf_error_code, recorded_at ON executions
WHEN OLD.outcome IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'execution outcome already recorded'); END;

CREATE TRIGGER executions_no_delete BEFORE DELETE ON executions
BEGIN SELECT RAISE(ABORT, 'executions are never deleted'); END;

CREATE TABLE action_events (
    event_id INTEGER PRIMARY KEY,
    action_row INTEGER NOT NULL REFERENCES actions (row_id),
    from_status TEXT,
    to_status TEXT NOT NULL,
    actor TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    error_code TEXT,
    at TEXT NOT NULL
);

CREATE TRIGGER action_events_on_insert AFTER INSERT ON actions
BEGIN
    INSERT INTO action_events (action_row, from_status, to_status, actor, attempt, at)
    VALUES (NEW.row_id, NULL, NEW.status, NEW.last_actor, NEW.attempts, NEW.created_at);
END;

CREATE TRIGGER action_events_on_status AFTER UPDATE OF status ON actions
BEGIN
    INSERT INTO action_events
        (action_row, from_status, to_status, actor, attempt, error_code, at)
    VALUES (NEW.row_id, OLD.status, NEW.status, NEW.last_actor, NEW.attempts,
            NEW.error_code, NEW.updated_at);
END;

CREATE TRIGGER action_events_no_update BEFORE UPDATE ON action_events
BEGIN SELECT RAISE(ABORT, 'action events are append-only'); END;

CREATE TRIGGER action_events_no_delete BEFORE DELETE ON action_events
BEGIN SELECT RAISE(ABORT, 'action events are append-only'); END;
"""

# Version 2 adds the not_sent status. A new database gets every transition from version
# 1 (which inserts TRANSITIONS); an existing one gets the new pairs here.
_SCHEMA_V2 = """
INSERT OR IGNORE INTO status_transitions VALUES ('executing', 'not_sent');
INSERT OR IGNORE INTO status_transitions VALUES ('not_sent', 'retry_allowed');
INSERT OR IGNORE INTO status_transitions VALUES ('not_sent', 'rejected');
"""

# Version 3 adds enquiry records and sync runs. Enquiries are linked to their proposed
# actions by actions.enquiry_id = enquiries.gmail_id. Neither table allows deletes; at
# most one sync run can be running at any time (enforced by the partial unique index,
# so also across processes). No email body is stored.
_SCHEMA_V3 = """
CREATE TABLE sync_runs (
    run_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed', 'interrupted')),
    requested_by TEXT NOT NULL CHECK (length(requested_by) BETWEEN 1 AND 120),
    max_messages INTEGER NOT NULL CHECK (max_messages >= 1),
    listed INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    deferred INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    CHECK ((status = 'running') = (finished_at IS NULL))
);

CREATE UNIQUE INDEX sync_runs_one_running ON sync_runs (status) WHERE status = 'running';

CREATE TRIGGER sync_runs_no_delete BEFORE DELETE ON sync_runs
BEGIN SELECT RAISE(ABORT, 'sync runs cannot be deleted'); END;

CREATE TRIGGER sync_runs_finished_once BEFORE UPDATE ON sync_runs
WHEN OLD.status != 'running'
BEGIN SELECT RAISE(ABORT, 'a finished sync run cannot change'); END;

CREATE TABLE enquiries (
    gmail_id TEXT PRIMARY KEY CHECK (length(gmail_id) BETWEEN 1 AND 64),
    thread_id TEXT,
    sender TEXT CHECK (length(sender) <= 320),
    subject TEXT CHECK (length(subject) <= 300),
    received_at TEXT,
    processing_status TEXT NOT NULL CHECK (processing_status IN ('processed', 'failed')),
    attempts INTEGER NOT NULL CHECK (attempts >= 1),
    error_code TEXT,
    extraction_status TEXT CHECK (extraction_status IN ('ok', 'blocked')),
    block_reason TEXT,
    contact_name TEXT,
    company TEXT,
    intent TEXT,
    summary TEXT CHECK (length(summary) <= 200),
    services TEXT NOT NULL DEFAULT '[]',
    classification TEXT,
    classification_reason TEXT,
    missing TEXT NOT NULL DEFAULT '[]',
    priority TEXT,
    duplicate_status TEXT,
    duplicate_reason TEXT,
    recommendations TEXT NOT NULL DEFAULT '[]',
    lead_skip TEXT,
    task_skip TEXT,
    sync_run_id INTEGER REFERENCES sync_runs (run_id),
    first_seen_at TEXT NOT NULL,
    processed_at TEXT NOT NULL,
    CHECK ((processing_status = 'failed') = (error_code IS NOT NULL))
);

CREATE INDEX enquiries_received ON enquiries (received_at);
CREATE INDEX actions_enquiry ON actions (enquiry_id);

CREATE TRIGGER enquiries_no_delete BEFORE DELETE ON enquiries
BEGIN SELECT RAISE(ABORT, 'enquiries cannot be deleted'); END;
"""

# Version 4: the outcome of the priority rule, kept so a reviewer can see why an
# enquiry has its priority (rule codes and the matched profile phrase, no email text).
_SCHEMA_V4 = """
ALTER TABLE enquiries ADD COLUMN priority_reason TEXT;
ALTER TABLE enquiries ADD COLUMN service_fit TEXT;
ALTER TABLE enquiries ADD COLUMN urgency_reason TEXT;
ALTER TABLE enquiries ADD COLUMN urgency_phrase TEXT CHECK (length(urgency_phrase) <= 100);
ALTER TABLE enquiries ADD COLUMN urgency_days INTEGER CHECK (urgency_days >= 0);
"""

# Version 5: plan runs. One explicit request from a person approves and executes one
# enquiry's plan; at most one run per enquiry is running at a time (partial unique
# index, also across processes). Finished runs are immutable; none are deleted.
_SCHEMA_V5 = """
CREATE TABLE plan_runs (
    run_id INTEGER PRIMARY KEY,
    enquiry_id TEXT NOT NULL,
    reviewer_id TEXT NOT NULL CHECK (length(reviewer_id) BETWEEN 1 AND 120),
    action_rows TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'finished', 'interrupted')),
    outcome TEXT CHECK (outcome IN ('completed', 'stopped', 'not_started')),
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    CHECK ((status = 'running') = (finished_at IS NULL)),
    CHECK (outcome IS NULL OR status = 'finished')
);
CREATE UNIQUE INDEX plan_runs_one_running ON plan_runs (enquiry_id) WHERE status = 'running';

CREATE TRIGGER plan_runs_no_delete BEFORE DELETE ON plan_runs
BEGIN SELECT RAISE(ABORT, 'plan runs cannot be deleted'); END;

CREATE TRIGGER plan_runs_finished_immutable BEFORE UPDATE ON plan_runs
WHEN OLD.status != 'running'
BEGIN SELECT RAISE(ABORT, 'finished plan runs cannot be changed'); END;
"""

# Version 6: reply drafts. The actions table accepts a third kind, and reply_contexts
# holds what a reply to each eligible enquiry needs: thread, recipient, subject, and the
# validated customer statements the drafter used, so a person's edits can be checked
# again. The text of a draft that failed its checks is never stored.
_SCHEMA_V6 = """
CREATE TABLE reply_contexts (
    enquiry_id TEXT PRIMARY KEY CHECK (length(enquiry_id) BETWEEN 1 AND 64),
    thread_id TEXT NOT NULL CHECK (length(thread_id) BETWEEN 1 AND 64),
    in_reply_to TEXT CHECK (in_reply_to IS NULL OR length(in_reply_to) <= 996),
    subject TEXT NOT NULL CHECK (length(subject) BETWEEN 1 AND 400),
    recipient TEXT CHECK (recipient IS NULL OR length(recipient) <= 254),
    recipient_source TEXT CHECK (recipient_source IN ('reply_to', 'sender')),
    no_recipient_reason TEXT,
    stated_email_differs INTEGER NOT NULL CHECK (stated_email_differs IN (0, 1)),
    draft_kind TEXT NOT NULL CHECK (draft_kind IN ('reply', 'clarification')),
    draft_request TEXT NOT NULL,
    ai_draft_status TEXT NOT NULL CHECK (ai_draft_status IN ('ok', 'blocked')),
    ai_block_reason TEXT,
    ai_violations TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK ((recipient IS NULL) = (recipient_source IS NULL)),
    CHECK ((recipient IS NULL) = (no_recipient_reason IS NOT NULL))
);

CREATE TRIGGER reply_contexts_no_update BEFORE UPDATE ON reply_contexts
BEGIN SELECT RAISE(ABORT, 'reply contexts cannot be changed'); END;

CREATE TRIGGER reply_contexts_no_delete BEFORE DELETE ON reply_contexts
BEGIN SELECT RAISE(ABORT, 'reply contexts cannot be deleted'); END;
"""
_KIND_CHECK_V1 = "kind IN ('crm.create_lead', 'crm.create_followup_task')"
_KIND_CHECK_V6 = (
    "kind IN ('crm.create_lead', 'crm.create_followup_task', 'mail.create_reply_draft')"
)


def _migrate_v6(conn: sqlite3.Connection) -> None:
    """Widen the actions kind CHECK in place, then add reply_contexts.

    SQLite cannot alter a CHECK constraint, and rebuilding actions would need foreign
    keys switched off (impossible inside the migration transaction) because four tables
    and the event triggers refer to it. SQLite documents editing the stored CREATE TABLE
    text for changes that leave the file format unchanged, such as removing a CHECK
    constraint. Widening one is of that kind: every existing row already satisfies the
    wider constraint. The schema version is bumped so every connection reloads it.
    """
    (sql,) = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'actions'"
    ).fetchone()
    if sql.count(_KIND_CHECK_V1) != 1:
        raise RuntimeError("The actions table does not have the expected kind constraint")
    (schema_version,) = conn.execute("PRAGMA schema_version").fetchone()
    conn.execute("PRAGMA writable_schema = ON")
    try:
        conn.execute(
            "UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = 'actions'",
            (sql.replace(_KIND_CHECK_V1, _KIND_CHECK_V6),),
        )
        conn.execute(f"PRAGMA schema_version = {schema_version + 1}")
    finally:
        conn.execute("PRAGMA writable_schema = OFF")
    for statement in _statements(_SCHEMA_V6):
        conn.execute(statement)


# Version 7: operational measurements per enquiry. Token counts are summed over every
# processing attempt that produced a result (failed, retried attempts included);
# processing_ms is the latest attempt's wall time; measured_attempts says how many of
# the enquiry's attempts were measured. Existing rows keep 0 measured attempts, so a
# record from before measurements existed is never read as costing nothing.
_SCHEMA_V7 = """
ALTER TABLE enquiries ADD COLUMN processing_ms REAL;
ALTER TABLE enquiries ADD COLUMN measured_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE enquiries ADD COLUMN extraction_input_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE enquiries ADD COLUMN extraction_output_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE enquiries ADD COLUMN drafting_input_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE enquiries ADD COLUMN drafting_output_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE enquiries ADD COLUMN untracked_calls INTEGER NOT NULL DEFAULT 0;
ALTER TABLE enquiries ADD COLUMN extraction_model TEXT;
ALTER TABLE enquiries ADD COLUMN drafting_model TEXT;
"""

Migration = str | Callable[[sqlite3.Connection], None]
MIGRATIONS: tuple[Migration, ...] = (
    _SCHEMA_V1,
    _SCHEMA_V2,
    _SCHEMA_V3,
    _SCHEMA_V4,
    _SCHEMA_V5,
    _migrate_v6,
    _SCHEMA_V7,
)


class StateConflict(Exception):
    """A compare-and-set found the row in another state; nothing was changed."""


@dataclass(frozen=True)
class ActionRow:
    row_id: int
    action_id: str
    version: int
    enquiry_id: str
    kind: str
    idempotency_key: str
    canonical_payload: str
    payload_hash: str
    status: Status
    attempts: int
    depends_on: int | None
    external_id: str | None
    error_code: str | None


@dataclass(frozen=True)
class Claim:
    """A claimed attempt. The token exists only here and in the call to the server."""

    execution_id: str
    token: str
    action_row: int
    attempt: int
    authorization_id: int


def timestamp(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("Timestamps must be timezone-aware")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _configure(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def connect(path: Path) -> sqlite3.Connection:
    """Open (creating if needed) and migrate the database. Autocommit mode: every
    multi-statement change runs inside an explicit BEGIN IMMEDIATE transaction."""
    if not path.exists():
        # Created with owner-only permissions where the platform supports them.
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    conn = _configure(sqlite3.connect(path, isolation_level=None))
    conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current > len(MIGRATIONS):
            raise RuntimeError(f"Database schema {current} is newer than this code")
        for number in range(current, len(MIGRATIONS)):
            step = MIGRATIONS[number]
            if callable(step):
                step(conn)
            else:
                for statement in _statements(step):
                    conn.execute(statement)
            if number == 0:
                conn.executemany(
                    "INSERT INTO status_transitions VALUES (?, ?)", sorted(TRANSITIONS)
                )
            conn.execute(f"PRAGMA user_version = {number + 1}")


def _statements(script: str) -> list[str]:
    statements, buffer = [], ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        raise ValueError("Incomplete SQL statement in migration")
    return statements


def open_readonly(path: Path) -> sqlite3.Connection:
    """A connection that cannot write, for approval verification."""
    return _configure(
        sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None)
    )


_CONSUMER_READ_TABLES = frozenset({"actions", "authorizations", "executions"})
_CONSUMER_UPDATE_COLUMNS = frozenset(
    {"consumed_at", "outcome", "sf_record_id", "sf_error_code", "recorded_at"}
)


def _consumer_authorizer(
    action: int, arg1: str | None, arg2: str | None, database: str | None, source: str | None
) -> int:
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and arg1 in _CONSUMER_READ_TABLES:
        return sqlite3.SQLITE_OK
    if (
        action == sqlite3.SQLITE_UPDATE
        and arg1 == "executions"
        and (arg2 in _CONSUMER_UPDATE_COLUMNS)
    ):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def open_consumer(path: Path) -> sqlite3.Connection:
    """The CRM server's only writable connection.

    The database must already exist. Only reads of the action tables and updates of
    the consumption and result columns of executions are allowed.
    """
    conn = _configure(
        sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, isolation_level=None)
    )
    conn.set_authorizer(_consumer_authorizer)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """BEGIN IMMEDIATE takes the write lock up front, so two writers serialize.

    Inside an open transaction it uses a savepoint instead: its changes are released
    into the enclosing transaction, or rolled back alone if it fails, and are committed
    only when the outermost transaction commits.
    """
    if conn.in_transaction:
        conn.execute("SAVEPOINT nested")
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK TO nested")
            conn.execute("RELEASE nested")
            raise
        conn.execute("RELEASE nested")
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


_ACTION_COLUMNS = (
    "row_id, action_id, version, enquiry_id, kind, idempotency_key, canonical_payload, "
    "payload_hash, status, attempts, depends_on, external_id, error_code"
)


def get_action(conn: sqlite3.Connection, row_id: int) -> ActionRow:
    row = conn.execute(
        f"SELECT {_ACTION_COLUMNS} FROM actions WHERE row_id = ?", (row_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"No action row {row_id}")
    return ActionRow(*row)


def _enabled_types_sql() -> str:
    return ", ".join(f"'{kind}'" for kind in ENABLED_AUTHORIZER_TYPES)


def _valid_grant(action: str, grant: str) -> str:
    """SQL condition: grant row `grant` is a valid authorization of action `action`.

    Valid means: a grant of an enabled authorizer type, for the action's current
    payload hash, not yet expired at :now, with no deny or revoke recorded after it.
    """
    return f"""(
        {grant}.action_row = {action}.row_id
        AND {grant}.decision = 'grant'
        AND {grant}.authorizer_type IN ({_enabled_types_sql()})
        AND {grant}.payload_hash = {action}.payload_hash
        AND {grant}.expires_at > :now
        AND NOT EXISTS (
            SELECT 1 FROM authorizations later
            WHERE later.action_row = {action}.row_id
              AND later.decision IN ('deny', 'revoke')
              AND later.authorization_id > {grant}.authorization_id
        )
    )"""


def insert_proposal(
    conn: sqlite3.Connection,
    envelope: Envelope,
    *,
    actor: str,
    now: datetime,
    depends_on: int | None = None,
) -> int:
    """Store a new action (version 1) as proposed and return its row ID."""
    with transaction(conn):
        return _insert(conn, envelope, actor=actor, now=now, depends_on=depends_on)


def insert_proposals(
    conn: sqlite3.Connection,
    lead: LeadAction | None,
    task: TaskAction | None,
    *,
    actor: str,
    now: datetime,
) -> tuple[int | None, int | None]:
    """Store an enquiry's Lead and Task proposals in one transaction.

    A Task that refers to the Lead proposed with it depends on that Lead's row.
    """
    with transaction(conn):
        lead_row = (
            None if lead is None else _insert(conn, lead, actor=actor, now=now, depends_on=None)
        )
        task_row = None
        if task is not None:
            depends_on = (
                lead_row
                if lead_row is not None and task.basis.duplicate_status == ("no_match")
                else None
            )
            task_row = _insert(conn, task, actor=actor, now=now, depends_on=depends_on)
        return lead_row, task_row


def supersede(
    conn: sqlite3.Connection,
    old_row: int,
    envelope: Envelope,
    *,
    actor: str,
    now: datetime,
) -> int:
    """Replace a proposed or approved version with the next version of the same action.

    The new version needs a fresh authorization of its own hash. A version that has been
    claimed can never be superseded.
    """
    with transaction(conn):
        old = get_action(conn, old_row)
        if str(envelope.action_id) != old.action_id or envelope.version != old.version + 1:
            raise ValueError("The new envelope must be the next version of the same action")
        if envelope.kind != old.kind:
            raise ValueError("A new version cannot change the action kind")
        _set_status(conn, old_row, ("proposed", "approved"), "superseded", actor=actor, now=now)
        return _insert(conn, envelope, actor=actor, now=now, depends_on=old.depends_on)


def _insert(
    conn: sqlite3.Connection,
    envelope: Envelope,
    *,
    actor: str,
    now: datetime,
    depends_on: int | None,
) -> int:
    text = canonical_json(envelope)
    # Stored text must parse back to the same envelope (it always does for a model
    # instance; this guards the invariant the CRM server relies on).
    parse_canonical(text)
    if depends_on is not None:
        dependency = get_action(conn, depends_on)
        if not (
            envelope.kind == "crm.create_followup_task"
            and dependency.kind == "crm.create_lead"
            and dependency.enquiry_id == envelope.enquiry_id
        ):
            raise ValueError("Only a task may depend on the Lead action of the same enquiry")
    at = timestamp(now)
    cursor = conn.execute(
        """INSERT INTO actions (action_id, version, enquiry_id, kind, idempotency_key,
               canonical_payload, payload_hash, status, depends_on, last_actor,
               created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?, ?, ?)""",
        (
            str(envelope.action_id),
            envelope.version,
            envelope.enquiry_id,
            envelope.kind,
            envelope.target.key,
            text,
            payload_hash(envelope),
            depends_on,
            actor,
            at,
            at,
        ),
    )
    return cursor.lastrowid


def insert_next_version(
    conn: sqlite3.Connection, envelope: Envelope, *, actor: str, now: datetime
) -> int:
    """Store a new reply version after every earlier version was declined or replaced,
    so a person can write a reply of their own after declining one. Only reply actions
    may start again this way; CRM actions change only through supersede."""
    if envelope.kind != REPLY_KIND:
        raise ValueError("Only a reply can start a new version after being declined")
    with transaction(conn):
        rows = conn.execute(
            "SELECT version, status, kind, enquiry_id FROM actions WHERE action_id = ?",
            (str(envelope.action_id),),
        ).fetchall()
        if not rows:
            raise ValueError("No earlier version; use insert_proposal")
        if any(status not in ("rejected", "superseded") for _, status, _, _ in rows):
            raise StateConflict("An earlier version is still open or was carried out")
        if any(
            kind != envelope.kind or enquiry != envelope.enquiry_id for _, _, kind, enquiry in rows
        ):
            raise ValueError("The new version must be the same action")
        if envelope.version != max(version for version, _, _, _ in rows) + 1:
            raise ValueError("The new envelope must be the next version")
        return _insert(conn, envelope, actor=actor, now=now, depends_on=None)


def _set_status(
    conn: sqlite3.Connection,
    row_id: int,
    expected: tuple[str, ...],
    new: str,
    *,
    actor: str,
    now: datetime,
    error_code: str | None = None,
    external_id: str | None = None,
) -> None:
    placeholders = ", ".join("?" for _ in expected)
    cursor = conn.execute(
        f"""UPDATE actions SET status = ?, last_actor = ?, updated_at = ?,
               error_code = ?, external_id = coalesce(?, external_id)
            WHERE row_id = ? AND status IN ({placeholders})""",
        (new, actor, timestamp(now), error_code, external_id, row_id, *expected),
    )
    if cursor.rowcount != 1:
        raise StateConflict(f"Action row {row_id} is not in {', '.join(expected)}")


def transition(
    conn: sqlite3.Connection,
    row_id: int,
    expected: tuple[str, ...],
    new: Status,
    *,
    actor: str,
    now: datetime,
    error_code: str | None = None,
    external_id: str | None = None,
) -> None:
    """Compare-and-set one action from one of the expected statuses to a new one.

    For execution results and reconciliation only. Approval, rejection, expiry,
    superseding, claiming and voiding have their own functions, so a status that
    implies an authorization can never be set without one.
    """
    if new not in _RESULT_STATUSES:
        raise ValueError(f"Status {new} is set by its own function, not by transition()")
    with transaction(conn):
        _set_status(
            conn,
            row_id,
            expected,
            new,
            actor=actor,
            now=now,
            error_code=error_code,
            external_id=external_id,
        )


def _decide(
    conn: sqlite3.Connection,
    row_id: int,
    shown_hash: str,
    decision: str,
    *,
    authorizer_id: str,
    interface: Interface,
    now: datetime,
    expires_at: datetime | None,
) -> int:
    cursor = conn.execute(
        """INSERT INTO authorizations (action_row, payload_hash, decision, authorizer_type,
               authorizer_id, interface, created_at, expires_at)
           VALUES (?, ?, ?, 'human', ?, ?, ?, ?)""",
        (
            row_id,
            shown_hash,
            decision,
            authorizer_id,
            interface,
            timestamp(now),
            None if expires_at is None else timestamp(expires_at),
        ),
    )
    return cursor.lastrowid


def grant(
    conn: sqlite3.Connection,
    row_id: int,
    shown_hash: str,
    *,
    authorizer_id: str,
    interface: Interface,
    now: datetime,
    ttl: timedelta,
) -> int:
    """Record a human grant for the hash the person was shown.

    The database refuses the grant if the hash is not the action's current hash. A
    proposed or expired action becomes approved; an action allowed to retry stays in
    retry_allowed and can be claimed again while the new grant is valid. A
    retry_allowed action that still holds a valid grant is not granted again.
    """
    if ttl <= timedelta(0):
        raise ValueError("ttl must be positive")
    actor = f"human:{authorizer_id}"
    with transaction(conn):
        status = get_action(conn, row_id).status
        if status not in ("proposed", "expired", "retry_allowed"):
            raise StateConflict(f"Action row {row_id} cannot be granted in status {status}")
        if (
            status == "retry_allowed"
            and conn.execute(
                f"""SELECT 1 FROM actions a JOIN authorizations g ON {_valid_grant("a", "g")}
                WHERE a.row_id = :row_id""",
                {"row_id": row_id, "now": timestamp(now)},
            ).fetchone()
        ):
            raise StateConflict(f"Action row {row_id} already holds a valid grant")
        authorization_id = _decide(
            conn,
            row_id,
            shown_hash,
            "grant",
            authorizer_id=authorizer_id,
            interface=interface,
            now=now,
            expires_at=now + ttl,
        )
        if status != "retry_allowed":
            _set_status(conn, row_id, (status,), "approved", actor=actor, now=now)
        return authorization_id


def deny(
    conn: sqlite3.Connection,
    row_id: int,
    shown_hash: str,
    *,
    authorizer_id: str,
    interface: Interface,
    now: datetime,
) -> int:
    """Reject a proposed action."""
    with transaction(conn):
        authorization_id = _decide(
            conn,
            row_id,
            shown_hash,
            "deny",
            authorizer_id=authorizer_id,
            interface=interface,
            now=now,
            expires_at=None,
        )
        _set_status(
            conn, row_id, ("proposed",), "rejected", actor=f"human:{authorizer_id}", now=now
        )
        return authorization_id


def revoke(
    conn: sqlite3.Connection,
    row_id: int,
    shown_hash: str,
    *,
    authorizer_id: str,
    interface: Interface,
    now: datetime,
) -> int:
    """Withdraw authorization from an action that has not started executing."""
    with transaction(conn):
        authorization_id = _decide(
            conn,
            row_id,
            shown_hash,
            "revoke",
            authorizer_id=authorizer_id,
            interface=interface,
            now=now,
            expires_at=None,
        )
        _set_status(
            conn,
            row_id,
            ("approved", "expired", "retry_allowed"),
            "rejected",
            actor=f"human:{authorizer_id}",
            now=now,
        )
        return authorization_id


def expire_approvals(conn: sqlite3.Connection, *, now: datetime) -> list[int]:
    """Move approved actions without a valid grant to expired; return their row IDs."""
    with transaction(conn):
        rows = [
            row_id
            for (row_id,) in conn.execute(
                f"""SELECT a.row_id FROM actions a
                    WHERE a.status = 'approved' AND NOT EXISTS (
                        SELECT 1 FROM authorizations g WHERE {_valid_grant("a", "g")}
                    )""",
                {"now": timestamp(now)},
            )
        ]
        for row_id in rows:
            _set_status(conn, row_id, ("approved",), "expired", actor="system", now=now)
        return rows


def withdraw_unclaimed(conn: sqlite3.Connection, row_id: int, *, now: datetime) -> bool:
    """Expire an approved action that was never claimed, so its grant cannot be used:
    another attempt then needs a fresh approval. Returns False (nothing changed) if the
    action is not approved."""
    with transaction(conn):
        try:
            _set_status(conn, row_id, ("approved",), "expired", actor="system", now=now)
        except StateConflict:
            return False
        return True


class PlanRunActive(Exception):
    """Another plan run for the same enquiry is running."""


def recover_stale_plan_runs(
    conn: sqlite3.Connection,
    *,
    now: datetime,
    stale_after: timedelta,
    enquiry_id: str | None = None,
) -> list[int]:
    """Interrupt running plan runs not updated for stale_after (their process ended)
    and expire any action they left approved but unclaimed. Returns their run IDs."""
    at = timestamp(now)
    where = "" if enquiry_id is None else "AND enquiry_id = :enquiry_id"
    with transaction(conn):
        stale = conn.execute(
            f"""SELECT run_id, action_rows FROM plan_runs
                WHERE status = 'running' AND updated_at < :cutoff {where}""",
            {"cutoff": timestamp(now - stale_after), "enquiry_id": enquiry_id},
        ).fetchall()
        for run_id, rows in stale:
            conn.execute(
                """UPDATE plan_runs SET status = 'interrupted', updated_at = ?, finished_at = ?
                   WHERE run_id = ?""",
                (at, at, run_id),
            )
            for row_id in json.loads(rows):
                withdraw_unclaimed(conn, row_id, now=now)
        return [run_id for run_id, _ in stale]


def start_plan_run(
    conn: sqlite3.Connection,
    enquiry_id: str,
    reviewer_id: str,
    action_rows: list[int],
    *,
    now: datetime,
) -> int:
    """Record a running plan run, or raise PlanRunActive if one is running for this
    enquiry (recover stale runs first). Call inside the transaction that verifies the
    run, so a refusal leaves no run behind."""
    at = timestamp(now)
    with transaction(conn):
        try:
            cursor = conn.execute(
                """INSERT INTO plan_runs (enquiry_id, reviewer_id, action_rows, status,
                       started_at, updated_at) VALUES (?, ?, ?, 'running', ?, ?)""",
                (enquiry_id, reviewer_id, json.dumps(action_rows), at, at),
            )
        except sqlite3.IntegrityError:
            raise PlanRunActive(enquiry_id) from None
        return cursor.lastrowid


def touch_plan_run(conn: sqlite3.Connection, run_id: int, *, now: datetime) -> None:
    """Mark a running plan run as alive (between its steps)."""
    with transaction(conn):
        conn.execute(
            "UPDATE plan_runs SET updated_at = ? WHERE run_id = ? AND status = 'running'",
            (timestamp(now), run_id),
        )


def finish_plan_run(
    conn: sqlite3.Connection,
    run_id: int,
    outcome: Literal["completed", "stopped", "not_started"],
    *,
    now: datetime,
) -> bool:
    """Close a running plan run. Returns False if it was no longer running (taken over
    as stale)."""
    at = timestamp(now)
    with transaction(conn):
        cursor = conn.execute(
            """UPDATE plan_runs SET status = 'finished', outcome = ?, updated_at = ?,
                   finished_at = ? WHERE run_id = ? AND status = 'running'""",
            (outcome, at, at, run_id),
        )
        return cursor.rowcount == 1


def claim(
    conn: sqlite3.Connection, row_id: int, *, now: datetime, actor: str = "executor"
) -> Claim:
    """Atomically start one attempt of an approved action; concurrent claims have one winner.

    Succeeds only if the action is approved or allowed to retry, has attempts left,
    holds a valid grant and, for a task that depends on a Lead, that Lead action has
    succeeded. Raises StateConflict otherwise, with nothing changed.
    """
    token = secrets.token_urlsafe(32)
    execution_id = secrets.token_hex(16)
    at = timestamp(now)
    with transaction(conn):
        cursor = conn.execute(
            f"""UPDATE actions SET status = 'executing', attempts = attempts + 1,
                   last_actor = :actor, updated_at = :now, error_code = NULL
                WHERE row_id = :row_id
                  AND status IN ('approved', 'retry_allowed')
                  AND attempts < {MAX_ATTEMPTS}
                  AND (depends_on IS NULL OR EXISTS (
                      SELECT 1 FROM actions dependency
                      WHERE dependency.row_id = actions.depends_on
                        AND dependency.status = 'succeeded'))
                  AND EXISTS (
                      SELECT 1 FROM authorizations g WHERE {_valid_grant("actions", "g")})""",
            {"now": at, "row_id": row_id, "actor": actor},
        )
        if cursor.rowcount != 1:
            raise StateConflict(f"Action row {row_id} cannot be claimed")
        attempt, authorization_id = conn.execute(
            f"""SELECT a.attempts, max(g.authorization_id) FROM actions a
                JOIN authorizations g ON {_valid_grant("a", "g")}
                WHERE a.row_id = :row_id""",
            {"now": at, "row_id": row_id},
        ).fetchone()
        conn.execute(
            """INSERT INTO executions (execution_id, action_row, authorization_id, attempt,
                   claim_token_sha256, claimed_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (execution_id, row_id, authorization_id, attempt, token_hash(token), at),
        )
    return Claim(execution_id, token, row_id, attempt, authorization_id)


def consume(conn: sqlite3.Connection, execution_id: str, token: str, *, now: datetime) -> bool:
    """Consume one claimed execution exactly once, before any external call.

    One UPDATE re-checks every condition that can change: the execution is neither
    consumed nor voided, the token matches, the action is executing this attempt, and
    the grant it was claimed under is still valid. True only for the single call that
    changed the row; every other call, concurrent or later, gets False.
    Runs on the CRM server's restricted connection (open_consumer).
    """
    cursor = conn.execute(
        f"""UPDATE executions SET consumed_at = :now
            WHERE execution_id = :execution_id
              AND claim_token_sha256 = :token_hash
              AND consumed_at IS NULL AND voided_at IS NULL
              AND EXISTS (
                  SELECT 1 FROM actions a JOIN authorizations g
                    ON g.authorization_id = executions.authorization_id
                  WHERE a.row_id = executions.action_row
                    AND a.status = 'executing'
                    AND a.attempts = executions.attempt
                    AND {_valid_grant("a", "g")})""",
        {"now": timestamp(now), "execution_id": execution_id, "token_hash": token_hash(token)},
    )
    return cursor.rowcount == 1


def record_outcome(
    conn: sqlite3.Connection,
    execution_id: str,
    outcome: Outcome,
    *,
    now: datetime,
    sf_record_id: str | None = None,
    sf_error_code: str | None = None,
) -> bool:
    """Record the result of a consumed execution, once. Runs on the server's connection."""
    cursor = conn.execute(
        """UPDATE executions SET outcome = ?, sf_record_id = ?, sf_error_code = ?,
               recorded_at = ?
           WHERE execution_id = ? AND consumed_at IS NOT NULL AND outcome IS NULL""",
        (outcome, sf_record_id, sf_error_code, timestamp(now), execution_id),
    )
    return cursor.rowcount == 1


def void(
    conn: sqlite3.Connection,
    execution_id: str,
    *,
    now: datetime,
    to_status: Literal["needs_review"] | None = None,
    error_code: str = "claim_voided",
    actor: str = "executor",
) -> bool:
    """Close the gate on a claimed execution the server never consumed.

    Races with consume() on the same row: exactly one of them wins. When the void
    wins, no write can happen for this attempt, and the action returns to the status
    it was claimed from, or to needs_review when to_status says so. When it loses, the
    action stays executing for the caller to resolve from the recorded outcome or by
    reconciliation.
    """
    with transaction(conn):
        cursor = conn.execute(
            """UPDATE executions SET voided_at = ?
               WHERE execution_id = ? AND consumed_at IS NULL AND voided_at IS NULL""",
            (timestamp(now), execution_id),
        )
        if cursor.rowcount != 1:
            return False
        row_id, attempt = conn.execute(
            "SELECT action_row, attempt FROM executions WHERE execution_id = ?",
            (execution_id,),
        ).fetchone()
        _set_status(
            conn,
            row_id,
            ("executing",),
            to_status or ("approved" if attempt == 1 else "retry_allowed"),
            actor=actor,
            now=now,
            error_code=error_code,
        )
        return True
