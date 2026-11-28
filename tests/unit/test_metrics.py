"""Operational measurements: what one processing attempt used, how it is stored with the
enquiry, and the metrics read back (latency, tokens, cost, coverage, outcomes)."""

import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

import pytest

from leadops import enquiries, metrics
from leadops.actions import store
from leadops.extraction_model import ExtractionModelError

from fake_crm import NOW
from fake_pipeline import FakeExtraction, message, processed

MAX = enquiries.MAX_PROCESSING_ATTEMPTS
PRICE_IN, PRICE_OUT = metrics.PRICES_PER_MTOK["claude-haiku-5-5"]


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = store.connect(tmp_path / "leadops.db")
    yield connection
    connection.close()


def call(input_tokens: int | None, output_tokens: int | None, model: str | None = "m") -> Any:
    return SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens, model=model)


def row(conn: sqlite3.Connection, gmail_id: str) -> dict[str, Any]:
    cursor = conn.execute("SELECT * FROM enquiries WHERE gmail_id = ?", (gmail_id,))
    names = [d[0] for d in cursor.description]
    return dict(zip(names, cursor.fetchone(), strict=True))


class ServerDown:
    """An extraction model whose every call fails before the model answers."""

    def complete(self, enquiry: Any, *, larger_output: bool = False) -> Any:
        raise ExtractionModelError("server_error", status_code=500)


# --- Usage of one attempt ---------------------------------------------------------


def test_stage_usage_sums_reported_tokens_and_counts_calls_without_them() -> None:
    usage = metrics.stage_usage([call(100, 50), call(None, None), call(30, 20)])

    assert usage == metrics.StageUsage(
        calls=3, input_tokens=130, output_tokens=70, untracked_calls=1, model="m"
    )
    assert metrics.stage_usage([]) == metrics.StageUsage()
    assert metrics.stage_usage([call(1, 1, "a"), call(1, 1, "b")]).model is None


def test_cost_uses_the_dated_price_and_never_guesses_an_unknown_model() -> None:
    assert metrics.token_cost("claude-haiku-5-5", 1_000_000, 1_000_000) == PRICE_IN + PRICE_OUT
    assert metrics.token_cost("an-unknown-model", 10, 10) is None
    assert metrics.token_cost(None, 10, 10) is None
    assert "checked " + metrics.PRICES_CHECKED in metrics.PRICE_BASIS


def test_reading_usage_never_raises() -> None:
    assert metrics.processing_usage(object(), 5.0) is None
    usage = metrics.processing_usage(processed(raw=message()), -3.0)
    assert usage is not None and usage.processing_ms == 0.0


# --- Stored with the enquiry --------------------------------------------------------


def test_a_processed_enquiry_stores_its_time_tokens_and_models(conn: sqlite3.Connection) -> None:
    raw = message()
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW, processing_ms=1234.5)

    stored = row(conn, raw.gmail_id)
    assert stored["processing_ms"] == 1234.5
    assert stored["measured_attempts"] == stored["attempts"] == 1
    assert (stored["extraction_input_tokens"], stored["extraction_output_tokens"]) == (100, 50)
    assert (stored["drafting_input_tokens"], stored["drafting_output_tokens"]) == (100, 50)
    assert stored["untracked_calls"] == 0
    assert stored["extraction_model"] == stored["drafting_model"] == "claude-haiku-5-5"


def test_a_failed_attempt_and_its_retry_are_both_counted_once(conn: sqlite3.Connection) -> None:
    raw = message()
    down = processed(raw=raw, extraction=ServerDown())
    assert enquiries.disposition(down).kind == "retry"
    enquiries.process_and_record(conn, down, raw, now=NOW, processing_ms=900.0)
    failed = row(conn, raw.gmail_id)
    assert (failed["processing_status"], failed["measured_attempts"]) == ("failed", 1)
    assert failed["untracked_calls"] >= 1  # the failed calls reported no tokens
    assert failed["extraction_input_tokens"] == 0

    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW, processing_ms=2000.0)
    done = row(conn, raw.gmail_id)
    assert (done["processing_status"], done["attempts"], done["measured_attempts"]) == (
        "processed",
        2,
        2,
    )
    assert done["processing_ms"] == 2000.0  # the attempt that produced the record
    assert done["extraction_input_tokens"] == 100  # the successful attempt's, added once
    assert done["untracked_calls"] == failed["untracked_calls"]


def test_an_attempt_that_failed_before_any_result_is_an_unmeasured_attempt(
    conn: sqlite3.Connection,
) -> None:
    enquiries.record_failure(conn, "x1", "ConnectionError", now=NOW)
    enquiries.record_failure(conn, "x1", "ConnectionError", now=NOW)

    stored = row(conn, "x1")
    assert (stored["attempts"], stored["measured_attempts"], stored["processing_ms"]) == (
        2,
        0,
        None,
    )


def test_a_measurement_problem_never_stops_the_enquiry_being_recorded(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any) -> Any:
        raise RuntimeError("measurement bug")

    monkeypatch.setattr(metrics, "stage_usage", broken)
    raw = message()
    recorded = enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)

    stored = row(conn, raw.gmail_id)
    assert recorded.disposition.kind == "processed"
    assert (stored["processing_status"], stored["measured_attempts"]) == ("processed", 0)


# --- Metrics read back -------------------------------------------------------------


def insert(conn: sqlite3.Connection, gmail_id: str, **fields: Any) -> None:
    values = {
        "processing_status": "processed",
        "attempts": 1,
        "first_seen_at": store.timestamp(NOW),
        "processed_at": store.timestamp(NOW),
        **fields,
    }
    if values["processing_status"] == "failed":
        values.setdefault("error_code", "e")
    names = ", ".join(["gmail_id", *values])
    marks = ", ".join("?" for _ in range(len(values) + 1))
    conn.execute(f"INSERT INTO enquiries ({names}) VALUES ({marks})", (gmail_id, *values.values()))


MEASURED = {
    "measured_attempts": 1,
    "extraction_input_tokens": 1000,
    "extraction_output_tokens": 100,
    "drafting_input_tokens": 1000,
    "drafting_output_tokens": 500,
    "extraction_model": "claude-haiku-5-5",
    "drafting_model": "claude-haiku-5-5",
}
ONE_COST = (2000 * PRICE_IN + 600 * PRICE_OUT) / 1_000_000


def test_history_without_measurements_is_counted_but_never_as_zero(
    conn: sqlite3.Connection,
) -> None:
    insert(conn, "old")  # recorded before measurements existed
    insert(conn, "new", processing_ms=4000.0, **MEASURED)

    window = metrics.operational_metrics(conn, NOW, MAX).all_time

    assert window.processed == 2
    assert window.latency == metrics.Latency(measured=1, mean_ms=4000.0, median_ms=4000.0)
    cost = window.cost
    assert (cost.enquiries, cost.fully_measured, cost.partly_measured, cost.unmeasured) == (
        2,
        1,
        0,
        1,
    )
    assert cost.estimated_cost_usd == pytest.approx(ONE_COST)
    assert cost.cost_per_enquiry_usd == pytest.approx(ONE_COST)  # not halved by the old one
    assert cost.partial is True


def test_latency_mean_and_median_cover_processed_enquiries_only(conn: sqlite3.Connection) -> None:
    for gmail_id, ms in (("a", 1000.0), ("b", 2000.0), ("c", 6000.0)):
        insert(conn, gmail_id, processing_ms=ms, **MEASURED)
    insert(conn, "f", processing_status="failed", processing_ms=99000.0, **MEASURED)

    latency = metrics.operational_metrics(conn, NOW, MAX).all_time.latency

    assert latency == metrics.Latency(measured=3, mean_ms=3000.0, median_ms=2000.0)


def test_cost_includes_failed_attempts_and_flags_partly_measured_enquiries(
    conn: sqlite3.Connection,
) -> None:
    insert(conn, "retried", attempts=3, **{**MEASURED, "measured_attempts": 2})
    insert(conn, "failing", processing_status="failed", attempts=1, **MEASURED)

    window = metrics.operational_metrics(conn, NOW, MAX).all_time

    assert (window.processed, window.retrying, window.given_up) == (1, 1, 0)
    cost = window.cost
    assert (cost.fully_measured, cost.partly_measured, cost.unmeasured) == (1, 1, 0)
    assert cost.estimated_cost_usd == pytest.approx(2 * ONE_COST)
    assert (cost.input_tokens, cost.output_tokens) == (4000, 1200)
    assert cost.partial is True


def test_an_unpriced_model_is_left_out_of_cost_and_reported(conn: sqlite3.Connection) -> None:
    insert(conn, "a", **MEASURED)
    insert(conn, "b", **{**MEASURED, "drafting_model": "another-model"})

    cost = metrics.operational_metrics(conn, NOW, MAX).all_time.cost

    assert (cost.priced_enquiries, cost.unpriced_enquiries) == (1, 1)
    assert cost.estimated_cost_usd == pytest.approx(ONE_COST)
    assert cost.partial is True


def test_nothing_recorded_gives_empty_metrics_not_zero_cost(conn: sqlite3.Connection) -> None:
    window = metrics.operational_metrics(conn, NOW, MAX).last_30_days

    assert window.processed == 0
    assert window.latency == metrics.Latency(0, None, None)
    assert (window.cost.estimated_cost_usd, window.cost.cost_per_enquiry_usd) == (None, None)
    assert window.cost.partial is False


def test_the_last_30_days_leave_older_records_out(conn: sqlite3.Connection) -> None:
    old = store.timestamp(NOW - timedelta(days=31))
    insert(conn, "old", processed_at=old, processing_ms=9000.0, **MEASURED)
    insert(conn, "new", processing_ms=1000.0, **MEASURED)

    result = metrics.operational_metrics(conn, NOW, MAX)

    assert (result.all_time.processed, result.last_30_days.processed) == (2, 1)
    assert result.last_30_days.latency.mean_ms == 1000.0
    assert result.last_30_days.cost.estimated_cost_usd == pytest.approx(ONE_COST)
    assert result.last_30_days.since == store.timestamp(NOW - timedelta(days=30))


def test_action_statuses_are_grouped_into_outcomes_by_kind() -> None:
    rows = [
        ("crm.create_lead", "succeeded", 2),
        ("crm.create_lead", "rejected", 1),
        ("crm.create_followup_task", "not_sent", 1),
        ("crm.create_followup_task", "retry_allowed", 1),
        ("crm.create_followup_task", "needs_review", 1),
        ("mail.create_reply_draft", "outcome_unknown", 1),
        ("mail.create_reply_draft", "proposed", 1),
        ("mail.create_reply_draft", "executing", 1),
        ("mail.create_reply_draft", "superseded", 3),
        ("crm.unknown_kind", "succeeded", 5),
    ]

    actions = metrics.group_outcomes(rows)

    zero = dict.fromkeys(metrics.OUTCOMES, 0)
    assert set(actions) == set(metrics.ACTION_KINDS)
    assert actions["crm.create_lead"] == {**zero, "succeeded": 2, "declined": 1}
    assert actions["crm.create_followup_task"] == {**zero, "failed": 2, "blocked": 1}
    assert actions["mail.create_reply_draft"] == {**zero, "uncertain": 1, "pending": 2}


def test_stored_proposals_are_counted_as_pending(conn: sqlite3.Connection) -> None:
    raw = message()
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)

    actions = metrics.operational_metrics(conn, NOW, MAX).all_time.actions

    assert actions["crm.create_lead"]["pending"] == 1
    assert actions["crm.create_followup_task"]["pending"] == 1
    assert actions["mail.create_reply_draft"]["pending"] == 1


def test_blocked_extractions_are_counted(conn: sqlite3.Connection) -> None:
    insert(conn, "a", extraction_status="blocked", block_reason="refusal")
    insert(conn, "b", extraction_status="ok")

    window = metrics.operational_metrics(conn, NOW, MAX).all_time

    assert (window.extraction_blocked, window.ai_drafts_blocked) == (1, 0)


def test_blocked_ai_drafts_are_counted_from_the_reply_context(conn: sqlite3.Connection) -> None:
    from fake_pipeline import FakeDrafting

    class Blocked(FakeDrafting):
        def complete(self, request: Any, *, larger_output: bool = False) -> Any:
            from fake_pipeline import reply

            return reply('{"body": "We can start on Monday for 5000 NOK.", "questions": []}')

    raw = message()
    enquiries.process_and_record(
        conn, processed(raw=raw, drafting=Blocked(), extraction=FakeExtraction()), raw, now=NOW
    )

    window = metrics.operational_metrics(conn, NOW, MAX).all_time

    assert window.ai_drafts_blocked == 1


def test_every_action_status_belongs_to_exactly_one_outcome_except_superseded() -> None:
    statuses = set(get_args(store.Status))
    grouped = [status for group in metrics.OUTCOMES.values() for status in group]

    assert len(grouped) == len(set(grouped))
    assert statuses - set(grouped) == {"superseded"}
    assert set(grouped) <= statuses


def test_the_last_30_days_count_changes_by_when_they_were_proposed(
    conn: sqlite3.Connection,
) -> None:
    old_raw = message().model_copy(update={"gmail_id": "old-1", "thread_id": "thread-old"})
    new_raw = message()
    enquiries.process_and_record(
        conn, processed(raw=old_raw), old_raw, now=NOW - timedelta(days=31)
    )
    enquiries.process_and_record(conn, processed(raw=new_raw), new_raw, now=NOW)

    result = metrics.operational_metrics(conn, NOW, MAX)

    for kind in metrics.ACTION_KINDS:
        assert result.all_time.actions[kind]["pending"] == 2
        assert result.last_30_days.actions[kind]["pending"] == 1
    assert (result.all_time.processed, result.last_30_days.processed) == (2, 1)
