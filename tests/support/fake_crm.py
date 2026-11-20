"""Fake Salesforce, search and clock for the execution gate and executor tests."""

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from leadops.actions.gate import Gate
from leadops.integrations.salesforce_adapter import (
    KEY_FIELDS,
    KeyFieldStatus,
    SalesforceAPIError,
    SalesforceWriteUncertain,
)

KINDS = {"create_lead": "crm.create_lead", "create_followup_task": "crm.create_followup_task"}
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
# Text that must never appear in tool results or logs.
SECRET_MESSAGE = "duplicate value found: kari@fjordbakeri.no on Fjord Bakeri"


@dataclass
class FakeSalesforce:
    """Salesforce for the gate: records every create and answers from configuration."""

    unique: dict[str, bool] = field(default_factory=lambda: {"Lead": True, "Task": True})
    records: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {"Lead": [], "Task": []}
    )
    people: set[str] = field(default_factory=set)
    create_effects: list[Any] = field(default_factory=list)
    key_check_error: Exception | None = None
    find_error: Exception | None = None
    posts: list[tuple[str, dict[str, str], bool]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def key_field_status(self, sobject: str) -> KeyFieldStatus:
        if self.key_check_error:
            raise self.key_check_error
        return KeyFieldStatus(True, self.unique[sobject], True, False)

    def find_by_key(self, sobject: str, key: str) -> list[dict[str, Any]]:
        if self.find_error:
            raise self.find_error
        return [r for r in self.records[sobject] if r[KEY_FIELDS[sobject]] == key][:2]

    def query(self, soql: str) -> list[dict[str, Any]]:
        return [{"Id": person} for person in self.people if f"'{person}'" in soql]

    def create_record(
        self, sobject: str, fields: dict[str, str], *, allow_duplicate_save: bool = False
    ) -> str:
        with self.lock:
            self.posts.append((sobject, dict(fields), allow_duplicate_save))
            effect = self.create_effects.pop(0) if self.create_effects else None
            if isinstance(effect, Exception):
                raise effect
            prefix = "00Q" if sobject == "Lead" else "00T"
            record_id = f"{prefix}jV{len(self.posts):013d}"
            self.records[sobject].append({"Id": record_id, **fields})
            if effect == "store_then_timeout":
                raise SalesforceWriteUncertain(None, "TIMEOUT", "timed out")
            return record_id


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Searches:
    """Search results by (criterion, value); a value of None raises."""

    results: dict[tuple[str, str], list[str] | None] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)

    def __call__(self, criterion: str, value: str) -> list[Any]:
        self.calls.append((criterion, value))
        found = self.results.get((criterion, value), [])
        if found is None:
            raise SalesforceAPIError(500, "UNKNOWN_EXCEPTION", SECRET_MESSAGE)
        return [type("Match", (), {"record_id": record_id})() for record_id in found]


class GateTools:
    """The write tools called in-process on a real gate, with failures injected."""

    def __init__(self, gate: Gate) -> None:
        self.gate = gate
        self.calls: list[str] = []
        self.fail_before = False
        self.fail_after = False
        self.reply: dict[str, Any] | None = None
        self.skip_server = False
        self.before: Callable[[], None] | None = None

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(name)
        if self.before:
            self.before()
        if self.fail_before:
            raise ConnectionError("pipe closed")
        if not self.skip_server:
            if name == "reconcile_action":
                result = self.gate.reconcile(arguments["action_row"], arguments["payload_hash"])
            else:
                result = self.gate.execute(
                    KINDS[name],  # type: ignore[arg-type]
                    arguments["execution_id"],
                    arguments["claim_token"],
                    arguments["payload_hash"],
                )
        if self.fail_after:
            raise TimeoutError("response lost")
        return self.reply if self.reply is not None else result.model_dump()
