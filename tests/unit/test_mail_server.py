import json
from datetime import UTC, datetime

import pytest

from leadops.integrations.gmail_adapter import GmailAuthError, RawEmail
from leadops.mcp_servers import mail_server
from leadops.mcp_servers.mail_server import MAX_HISTORY_SUBJECT_LENGTH

SENDER = "ingvild@bryggen.no"


def email(gmail_id: str, from_address: str = SENDER, subject: str = "Hello") -> RawEmail:
    return RawEmail(
        gmail_id=gmail_id,
        thread_id=f"t{gmail_id}",
        rfc_message_id=None,
        from_address=from_address,
        subject=subject,
        received_at=datetime(2026, 10, 1, tzinfo=UTC),
        body_text="Body text that must not appear in sender history",
    )


class FakeMail:
    def __init__(self, messages: list[RawEmail] | None = None) -> None:
        self.messages = {message.gmail_id: message for message in messages or []}
        self.queries: list[str] = []
        self.auth_error = False

    def list_message_ids(self, query: str, max_results: int) -> list[str]:
        if self.auth_error:
            raise GmailAuthError("Gmail authorization is missing or no longer valid.")
        self.queries.append(query)
        return list(self.messages)[:max_results]

    def get_message(self, message_id: str) -> RawEmail:
        return self.messages[message_id]


def server_with(mail: FakeMail):
    return mail_server.create_server("read", lambda: mail, lambda: "label:leadops-inbound")


def text_of(result) -> str:
    return " ".join(block.text for block in result.content)


def test_list_new_enquiries_uses_the_configured_query(call_tool) -> None:
    mail = FakeMail([email("a1"), email("b2")])

    result = call_tool(server_with(mail), "list_new_enquiries", {"max_results": 5})

    assert result.structuredContent["result"] == ["a1", "b2"]
    assert mail.queries == ["label:leadops-inbound"]


def test_get_enquiry_returns_the_email(call_tool) -> None:
    result = call_tool(server_with(FakeMail([email("a1")])), "get_enquiry", {"message_id": "a1"})

    assert result.structuredContent["gmail_id"] == "a1"
    assert result.structuredContent["body_text"].startswith("Body text")


def test_get_enquiry_rejects_malformed_ids(call_tool) -> None:
    result = call_tool(server_with(FakeMail()), "get_enquiry", {"message_id": "a1/../x"})

    assert result.isError


def test_sender_history_has_ids_dates_and_short_subjects_only(call_tool) -> None:
    mail = FakeMail(
        [email("a1", subject="S" * 300), email("b2", from_address="ingvild@BRYGGEN.no")]
    )

    result = call_tool(
        server_with(mail), "get_sender_history", {"sender_email": " ingvild@Bryggen.NO"}
    )

    assert mail.queries == [f'from:"{SENDER}"']
    history = result.structuredContent["result"]
    assert [item["gmail_id"] for item in history] == ["a1", "b2"]
    assert set(history[0]) == {"gmail_id", "thread_id", "subject", "received_at"}
    assert len(history[0]["subject"]) == MAX_HISTORY_SUBJECT_LENGTH
    assert "Body text" not in json.dumps(result.structuredContent) + text_of(result)


def test_sender_history_drops_messages_from_other_addresses(call_tool) -> None:
    mail = FakeMail([email("a1"), email("b2", from_address="someone@else.no")])

    result = call_tool(server_with(mail), "get_sender_history", {"sender_email": SENDER})

    assert [item["gmail_id"] for item in result.structuredContent["result"]] == ["a1"]


def test_sender_history_compares_local_part_exactly(call_tool) -> None:
    mail = FakeMail([email("a1"), email("b2", from_address="Ingvild@bryggen.no")])

    result = call_tool(
        server_with(mail), "get_sender_history", {"sender_email": "Ingvild@bryggen.no"}
    )

    assert [item["gmail_id"] for item in result.structuredContent["result"]] == ["b2"]


@pytest.mark.parametrize(
    "sender, from_address",
    [
        ("øystein@blåbær.no", "øystein@blåbær.no"),
        ("øystein@blåbær.no", "øystein@xn--blbr-roah.no"),
        ("øystein@blåbær.no", "øystein@BLÅBÆR.no"),
        ("åse@bryggen.no", "åse@bryggen.no"),
        ("пользователь@пример.рф", "пользователь@пример.рф"),
    ],
)
def test_sender_history_accepts_international_addresses(
    sender: str, from_address: str, call_tool
) -> None:
    mail = FakeMail([email("a1", from_address=from_address), email("b2")])

    result = call_tool(server_with(mail), "get_sender_history", {"sender_email": sender})

    assert not result.isError
    assert [item["gmail_id"] for item in result.structuredContent["result"]] == ["a1"]


@pytest.mark.parametrize(
    "sender",
    ["a{b}@bryggen.no", "a|b@bryggen.no", "OR@bryggen.no", "-from@bryggen.no"],
)
def test_sender_with_gmail_operator_characters_is_quoted(sender: str, call_tool) -> None:
    mail = FakeMail([email("a1"), email("b2", from_address=sender)])

    result = call_tool(server_with(mail), "get_sender_history", {"sender_email": sender})

    assert mail.queries == [f'from:"{sender}"']
    assert [item["gmail_id"] for item in result.structuredContent["result"]] == ["b2"]


def test_sender_history_drops_lookalike_and_invalid_from_addresses(call_tool) -> None:
    mail = FakeMail(
        [
            email("a1"),
            email("b2", from_address="ingvild@brуggen.no"),
            email("c3", from_address="Ingvild <ingvild@bryggen.no>"),
            email("d4", from_address=""),
        ]
    )

    result = call_tool(server_with(mail), "get_sender_history", {"sender_email": SENDER})

    assert [item["gmail_id"] for item in result.structuredContent["result"]] == ["a1"]


@pytest.mark.parametrize(
    "sender",
    [
        "ingvild@bryggen.no OR label:inbox",
        "ingvild@bryggen.no}",
        '"ingvild"@bryggen.no',
        "(ingvild@bryggen.no)",
        "ingvild@bryggen.no -from:x",
        "not-an-address",
        "",
        ".ingvild@bryggen.no",
        "ingvild@-bryggen.no",
        "ingvild@bryggen.local",
        "ingvild@bryggen.no\r\nBcc: x@y.no",
        'ingvild"@bryggen.no',
    ],
)
def test_sender_history_rejects_anything_but_a_plain_address(sender: str, call_tool) -> None:
    mail = FakeMail([email("a1")])

    result = call_tool(server_with(mail), "get_sender_history", {"sender_email": sender})

    assert result.isError
    assert mail.queries == []


def test_gmail_auth_error_is_reported_to_the_client(call_tool) -> None:
    mail = FakeMail()
    mail.auth_error = True

    result = call_tool(server_with(mail), "list_new_enquiries", {})

    assert result.isError
    assert "authorization" in text_of(result)
