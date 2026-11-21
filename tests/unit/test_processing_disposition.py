"""Which blocked extractions are final, retried by later syncs, or stop a sync as a
configuration problem. Outcomes come from the real extraction pipeline with fake models."""

import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest

from leadops import enquiries
from leadops.actions import store
from leadops.enquiries import Disposition
from leadops.extraction_model import EnquiryTooLongError, ExtractionModelError, ModelReply
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import EnquiryResult, process_enquiry
from leadops.sync import SyncService

from fake_crm import NOW, Clock
from fake_pipeline import (
    PROFILE,
    FakeCrm,
    FakeDrafting,
    FakeExtraction,
    RefusingExtraction,
    message,
    reply,
)


class FailingModel:
    def __init__(self, kind: str, status_code: int | None = None) -> None:
        self.kind = kind
        self.status_code = status_code
        self.calls = 0

    def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
        self.calls += 1
        raise ExtractionModelError(self.kind, status_code=self.status_code)  # type: ignore[arg-type]


class UnusableModel:
    """Returns unusable replies of the given kinds, one per attempt."""

    def __init__(self, *kinds: str) -> None:
        self.kinds = list(kinds)

    def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
        kind = self.kinds.pop(0)
        good = reply("{}")
        if kind == "max_tokens":
            return replace(good, stop_reason="max_tokens")
        if kind == "context_window":
            return replace(good, stop_reason="model_context_window_exceeded")
        if kind == "unexpected_stop":
            return replace(good, stop_reason="pause_turn")
        if kind == "no_text":
            return replace(good, text=None)
        if kind == "invalid_json":
            return replace(good, text="{not json")
        if kind == "not_object":
            return replace(good, text="[1, 2]")
        raise AssertionError(kind)


class TooLongModel:
    def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
        raise EnquiryTooLongError(100_000)


class EmptyModel:
    def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
        return FakeExtraction(
            contact_name=None,
            company_name=None,
            email=None,
            intent=None,
            intent_detail=None,
            timeline=None,
            requirements=[],
        ).complete(enquiry)


def result_with(model: Any, gmail_id: str = "m1") -> tuple[EnquiryResult, RawEmail]:
    raw = message().model_copy(update={"gmail_id": gmail_id})

    async def go() -> EnquiryResult:
        return await process_enquiry(
            raw,
            extraction_model=model,
            drafting_model=FakeDrafting(),
            profile=PROFILE,
            crm_session=FakeCrm(),
        )

    return anyio.run(go), raw


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(db_path)
    yield connection
    connection.close()


# The classification


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (RefusingExtraction(), Disposition("processed")),
        (TooLongModel(), Disposition("processed")),
        (EmptyModel(), Disposition("processed")),
        (FakeExtraction(), Disposition("processed")),
        (FailingModel("rate_limited", 429), Disposition("retry", "model_rate_limited")),
        (FailingModel("server_error", 500), Disposition("retry", "model_server_error")),
        (FailingModel("server_error", 529), Disposition("retry", "model_server_error")),
        (FailingModel("timeout"), Disposition("retry", "model_timeout")),
        (FailingModel("connection"), Disposition("retry", "model_connection")),
        (FailingModel("invalid_response", 200), Disposition("retry", "model_invalid_response")),
        (
            FailingModel("authentication", 401),
            Disposition("configuration", "model_authentication_401"),
        ),
        (
            FailingModel("authentication", 403),
            Disposition("configuration", "model_authentication_403"),
        ),
        (
            FailingModel("client_error", 404),
            Disposition("configuration", "model_client_error_404"),
        ),
        (FailingModel("client_error", 400), Disposition("processed")),
        (FailingModel("client_error", 413), Disposition("processed")),
        (FailingModel("client_error", 422), Disposition("processed")),
        (UnusableModel("max_tokens", "max_tokens"), Disposition("processed")),
        (UnusableModel("context_window", "context_window"), Disposition("processed")),
        (UnusableModel("invalid_json", "max_tokens"), Disposition("processed")),
        (UnusableModel("max_tokens", "invalid_json"), Disposition("processed")),
        (
            UnusableModel("invalid_json", "invalid_json"),
            Disposition("retry", "model_output_invalid_json"),
        ),
        (
            UnusableModel("no_text", "not_object"),
            Disposition("retry", "model_output_not_object"),
        ),
        (
            UnusableModel("unexpected_stop", "no_text"),
            Disposition("retry", "model_output_no_text"),
        ),
    ],
)
def test_each_blocked_outcome_gets_its_disposition(model: Any, expected: Disposition) -> None:
    result, _ = result_with(model)
    assert enquiries.disposition(result) == expected


def test_the_outcomes_used_are_the_ones_named() -> None:
    assert result_with(RefusingExtraction())[0].extraction.block_reason == "refusal"
    assert result_with(TooLongModel())[0].extraction.block_reason == "enquiry_too_long"
    assert result_with(EmptyModel())[0].extraction.block_reason == "no_usable_details"
    assert result_with(FailingModel("timeout"))[0].extraction.block_reason == "api_error"
    exhausted = result_with(UnusableModel("invalid_json", "invalid_json"))[0]
    assert exhausted.extraction.block_reason == "attempts_exhausted"


# Recording


def test_a_refusal_is_recorded_as_processed_for_manual_review(conn: sqlite3.Connection) -> None:
    result, raw = result_with(RefusingExtraction())
    recorded = enquiries.process_and_record(conn, result, raw, now=NOW)
    assert recorded.disposition.kind == "processed"
    record = enquiries.get(conn, "m1")
    assert record is not None
    assert (record.processing_status, record.block_reason) == ("processed", "refusal")
    assert enquiries.needs_processing(conn, ["m1"]) == []


def test_a_temporary_failure_is_a_failed_attempt_with_the_message_details(
    conn: sqlite3.Connection,
) -> None:
    result, raw = result_with(FailingModel("rate_limited", 429))
    recorded = enquiries.process_and_record(conn, result, raw, now=NOW)
    assert recorded.disposition == Disposition("retry", "model_rate_limited")
    record = enquiries.get(conn, "m1")
    assert record is not None
    assert (record.processing_status, record.attempts, record.error_code) == (
        "failed",
        1,
        "model_rate_limited",
    )
    assert (record.subject, record.sender, record.received_at) == (
        raw.subject,
        raw.from_address,
        store.timestamp(raw.received_at),
    )
    assert record.classification is None and record.summary is None
    assert enquiries.needs_processing(conn, ["m1"]) == ["m1"]
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


def test_temporary_failures_stop_at_the_attempt_limit(conn: sqlite3.Connection) -> None:
    for _ in range(enquiries.MAX_PROCESSING_ATTEMPTS):
        result, raw = result_with(FailingModel("server_error", 529))
        enquiries.process_and_record(conn, result, raw, now=NOW)
    record = enquiries.get(conn, "m1")
    assert record is not None and record.attempts == enquiries.MAX_PROCESSING_ATTEMPTS
    assert enquiries.needs_processing(conn, ["m1"]) == []


def test_a_success_after_temporary_failures_is_processed(conn: sqlite3.Connection) -> None:
    result, raw = result_with(FailingModel("timeout"))
    enquiries.process_and_record(conn, result, raw, now=NOW)
    result, raw = result_with(FakeExtraction())
    enquiries.process_and_record(conn, result, raw, now=NOW)
    record = enquiries.get(conn, "m1")
    assert record is not None
    assert (record.processing_status, record.attempts, record.error_code) == ("processed", 2, None)
    assert record.classification == "qualified"


def test_a_configuration_problem_records_nothing(conn: sqlite3.Connection, db_path: Path) -> None:
    before = "\n".join(sqlite3.connect(db_path).iterdump())
    result, raw = result_with(FailingModel("authentication", 401))
    recorded = enquiries.process_and_record(conn, result, raw, now=NOW)
    assert recorded.disposition.kind == "configuration"
    assert enquiries.get(conn, "m1") is None
    assert "\n".join(sqlite3.connect(db_path).iterdump()) == before
    assert enquiries.needs_processing(conn, ["m1"]) == ["m1"]


def test_a_temporary_failure_never_overwrites_a_processed_record(
    conn: sqlite3.Connection,
) -> None:
    result, raw = result_with(FakeExtraction())
    enquiries.process_and_record(conn, result, raw, now=NOW)
    before = enquiries.get(conn, "m1")
    result, raw = result_with(FailingModel("timeout"))
    enquiries.process_and_record(conn, result, raw, now=NOW)
    assert enquiries.get(conn, "m1") == before


# Through a sync


def sync_with(conn: sqlite3.Connection, models: dict[str, list[Any]], ids: list[str]) -> Any:
    async def inbox(limit: int) -> list[str]:
        return ids

    async def process(gmail_id: str) -> tuple[EnquiryResult, RawEmail]:
        raw = message().model_copy(update={"gmail_id": gmail_id})
        model = models[gmail_id].pop(0)
        result = await process_enquiry(
            raw,
            extraction_model=model,
            drafting_model=FakeDrafting(),
            profile=PROFILE,
            crm_session=FakeCrm(),
        )
        return result, raw

    service = SyncService(
        conn, inbox=inbox, process=process, max_messages=10, list_limit=50, clock=Clock()
    )
    return anyio.run(service.sync, "faisa")


def test_a_sync_retries_temporary_failures_on_later_runs(conn: sqlite3.Connection) -> None:
    models = {
        "m1": [FailingModel("rate_limited", 429), FakeExtraction()],
        "m2": [RefusingExtraction()],
    }
    first = sync_with(conn, models, ["m1", "m2"])
    assert (first.status, first.processed, first.failed) == ("completed", 1, 1)
    second = sync_with(conn, models, ["m1", "m2"])
    assert (second.skipped, second.processed, second.failed) == (1, 1, 0)
    assert enquiries.get(conn, "m1").processing_status == "processed"  # type: ignore[union-attr]
    assert enquiries.get(conn, "m2").block_reason == "refusal"  # type: ignore[union-attr]
    assert models == {"m1": [], "m2": []}


def test_a_sync_stops_at_a_configuration_problem_and_keeps_the_messages_new(
    conn: sqlite3.Connection,
) -> None:
    models = {
        "m1": [FakeExtraction()],
        "m2": [FailingModel("authentication", 401), FakeExtraction()],
        "m3": [FakeExtraction()],
    }
    run = sync_with(conn, models, ["m1", "m2", "m3"])
    assert (run.status, run.error_code) == ("failed", "model_authentication_401")
    assert (run.processed, run.failed) == (1, 0)
    assert enquiries.get(conn, "m2") is None and enquiries.get(conn, "m3") is None
    assert len(models["m3"]) == 1
    fixed = sync_with(conn, models, ["m1", "m2", "m3"])
    assert (fixed.status, fixed.skipped, fixed.processed) == ("completed", 1, 2)
    assert enquiries.get(conn, "m2").attempts == 1  # type: ignore[union-attr]


def test_permanent_output_problems_are_not_retried_by_a_sync(conn: sqlite3.Connection) -> None:
    models = {"m1": [UnusableModel("max_tokens", "max_tokens")]}
    run = sync_with(conn, models, ["m1"])
    assert (run.processed, run.failed) == (1, 0)
    again = sync_with(conn, {}, ["m1"])
    assert (again.skipped, again.processed) == (1, 0)
    record = enquiries.get(conn, "m1")
    assert record is not None
    assert (record.processing_status, record.block_reason) == ("processed", "attempts_exhausted")
