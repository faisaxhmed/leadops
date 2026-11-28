"""Simulated Gmail for the reply-draft tests: an in-memory mailbox with drafts, and the
mail write tools called in-process on a real mail gate. Nothing is sent anywhere."""

import base64
import email
import threading
from dataclasses import dataclass, field
from email.policy import default
from typing import Any

from leadops.actions.mail_gate import MailGate
from leadops.integrations.gmail_drafts import (
    DRAFT_HEADER,
    DraftCopy,
    GmailDraftUncertain,
    GmailUnavailable,
)


@dataclass
class FakeDrafts:
    """The mail gate's DraftWriter over an in-memory mailbox.

    messages: Gmail message IDs that exist. drafts: what Gmail holds, by draft ID.
    create_effects: per create call, an exception to raise or "store_then_timeout"
    (the draft is saved but the reply is lost). unavailable: every read fails.
    """

    messages: set[str] = field(default_factory=set)
    drafts: dict[str, dict[str, Any]] = field(default_factory=dict)
    create_effects: list[Any] = field(default_factory=list)
    unavailable: bool = False
    creates: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def message_exists(self, message_id: str) -> bool:
        if self.unavailable:
            raise GmailUnavailable("transport")
        return message_id in self.messages

    def drafts_with_key(self, thread_id: str, key: str) -> list[DraftCopy]:
        if self.unavailable:
            raise GmailUnavailable("transport")
        return [
            self.copy(draft_id)
            for draft_id, stored in self.drafts.items()
            if stored["thread_id"] == thread_id and stored["key"] == key
        ]

    def copy(self, draft_id: str) -> DraftCopy:
        stored = self.drafts[draft_id]
        return DraftCopy(
            draft_id=draft_id,
            key=stored["key"],
            to=stored["to"],
            subject=stored["subject"],
            in_reply_to=stored["in_reply_to"],
            body=stored["body"],
        )

    def create_draft(self, raw: str, thread_id: str) -> str:
        with self.lock:
            effect = self.create_effects.pop(0) if self.create_effects else None
            if isinstance(effect, Exception):
                raise effect
            message = email.message_from_bytes(base64.urlsafe_b64decode(raw), policy=default)
            draft_id = f"r-{len(self.drafts) + 1:019d}"
            self.drafts[draft_id] = {
                "thread_id": thread_id,
                "key": message[DRAFT_HEADER],
                "to": message["To"],
                "subject": message["Subject"],
                "in_reply_to": message["In-Reply-To"],
                "body": message.get_content(),
                "raw": raw,
            }
            self.creates.append(draft_id)
            if effect == "store_then_timeout":
                raise GmailDraftUncertain("transport")
            return draft_id


class MailGateTools:
    """The mail write tools called in-process on a real mail gate."""

    def __init__(self, gate: MailGate) -> None:
        self.gate = gate
        self.calls: list[str] = []

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(name)
        if name == "reconcile_action":
            result = self.gate.reconcile(arguments["action_row"], arguments["payload_hash"])
        elif name == "create_reply_draft":
            result = self.gate.execute(
                arguments["execution_id"], arguments["claim_token"], arguments["payload_hash"]
            )
        else:
            raise LookupError(f"the mail server has no tool {name}")
        return result.model_dump()
