import importlib.util
import io
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from leadops.actions import store
from leadops.actions.authorization import AuthorizationService, Reviewer
from leadops.actions.gate import lead_fields, task_fields
from leadops.integrations.salesforce_adapter import (
    SalesforceAPIError,
    SalesforceWriteFailed,
    SalesforceWriteUncertain,
)

from action_factories import lead_envelope, task_envelope
from fake_crm import NOW, FakeSalesforce

ROOT = Path(__file__).resolve().parents[2]
LEAD_ID = "00QjV0000067B1hUAE"
TASK_ID = "00TjV00000A1b2cUAB"
DUPLICATE_VALUE = SalesforceWriteFailed(400, "DUPLICATE_VALUE", "duplicate value found")
DUPLICATES_DETECTED = SalesforceWriteFailed(400, "DUPLICATES_DETECTED", "matching lead")


@pytest.fixture
def smoke(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    path = ROOT / "scripts" / "smoke_duplicate_keys.py"
    spec = importlib.util.spec_from_file_location("smoke_duplicate_keys", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def executed(conn: sqlite3.Connection, envelope: Any, record_id: str, depends_on: Any) -> int:
    row_id = store.insert_proposal(conn, envelope, actor="p", now=NOW, depends_on=depends_on)
    AuthorizationService(conn, ttl=timedelta(hours=24), clock=lambda: NOW).grant(
        row_id, store.get_action(conn, row_id).payload_hash, Reviewer("faisa", "cli")
    )
    store.claim(conn, row_id, now=NOW)
    store.transition(
        conn, row_id, ("executing",), "succeeded", actor="executor", now=NOW, external_id=record_id
    )
    return row_id


@pytest.fixture
def org(tmp_path: Path) -> Iterator[tuple[Path, FakeSalesforce, Any, Any]]:
    path = tmp_path / "leadops.db"
    conn = store.connect(path)
    lead, task = lead_envelope(), task_envelope()
    lead_row = executed(conn, lead, LEAD_ID, None)
    executed(conn, task, TASK_ID, lead_row)
    conn.close()
    sf = FakeSalesforce()
    sf.records["Lead"].append({"Id": LEAD_ID, **lead_fields(lead)})
    sf.records["Task"].append({"Id": TASK_ID, **task_fields(task, LEAD_ID)})
    yield path, sf, lead, task


def run(smoke: Any, path: Path, sf: FakeSalesforce, lead_row: int = 1, task_row: int = 2) -> Any:
    conn = store.open_readonly(path)
    out = io.StringIO()
    try:
        code = smoke.run(conn, sf, lead_row, task_row, out)
    finally:
        conn.close()
    return code, out.getvalue()


def dump(path: Path) -> str:
    connection = sqlite3.connect(path)
    try:
        return "\n".join(connection.iterdump())
    finally:
        connection.close()


# Opt-in


def test_the_script_needs_the_live_opt_in_and_the_confirmation_flag(
    smoke: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)
    argv = ["--lead-row", "1", "--task-row", "2", smoke.CONFIRM_FLAG]
    assert smoke.main(argv) == 2
    monkeypatch.setenv("LEADOPS_LIVE", "1")
    assert smoke.main(argv[:-1]) == 2


# Expected outcomes


def test_both_duplicate_value_rejections_prove_the_unique_keys(smoke: Any, org: Any) -> None:
    path, sf, lead, task = org
    sf.create_effects.extend([DUPLICATE_VALUE, DUPLICATE_VALUE])
    before = dump(path)
    code, out = run(smoke, path, sf)
    assert code == 0
    assert "Lead unique key enforcement: proven (DUPLICATE_VALUE)" in out
    assert "Task unique key enforcement: proven (DUPLICATE_VALUE)" in out
    assert "each key still finds only the original record" in out
    assert out.strip().endswith("PASS")
    assert sf.posts == [
        ("Lead", lead_fields(lead), False),
        ("Task", task_fields(task, LEAD_ID), False),
    ]
    assert dump(path) == before


def test_a_duplicate_rule_rejection_is_safe_but_not_proof(smoke: Any, org: Any) -> None:
    path, sf, _, _ = org
    sf.create_effects.extend([DUPLICATES_DETECTED, DUPLICATE_VALUE])
    code, out = run(smoke, path, sf)
    assert code == 0
    assert "Lead: rejected with DUPLICATES_DETECTED" in out
    assert "Lead unique key enforcement: NOT proven" in out
    assert "nothing was written" in out
    assert "Task unique key enforcement: proven (DUPLICATE_VALUE)" in out
    assert [post[0] for post in sf.posts] == ["Lead", "Task"]
    assert sf.posts[0][2] is False


# Anything else stops at once


def test_an_accepted_lead_stops_before_the_task(smoke: Any, org: Any) -> None:
    path, sf, _, _ = org
    code, out = run(smoke, path, sf)
    assert code == 1
    new_id = sf.records["Lead"][-1]["Id"]
    assert f"Lead: ACCEPTED as {new_id}" in out and "Delete record" in out
    assert [post[0] for post in sf.posts] == ["Lead"]


def test_an_accepted_task_is_reported(smoke: Any, org: Any) -> None:
    path, sf, _, _ = org
    sf.create_effects.append(DUPLICATE_VALUE)
    code, out = run(smoke, path, sf)
    assert code == 1
    assert f"Task: ACCEPTED as {sf.records['Task'][-1]['Id']}" in out


def test_an_uncertain_lead_stops_and_asks_for_a_manual_check(smoke: Any, org: Any) -> None:
    path, sf, _, _ = org
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "timed out"))
    code, out = run(smoke, path, sf)
    assert code == 1
    assert "outcome unknown (TIMEOUT)" in out and "Check Salesforce by hand" in out
    assert [post[0] for post in sf.posts] == ["Lead"]


def test_another_lead_rejection_skips_the_task(smoke: Any, org: Any) -> None:
    path, sf, _, _ = org
    sf.create_effects.append(SalesforceWriteFailed(400, "FIELD_CUSTOM_VALIDATION_EXCEPTION", "x"))
    code, out = run(smoke, path, sf)
    assert code == 1
    assert "unexpected rejection FIELD_CUSTOM_VALIDATION_EXCEPTION" in out
    assert [post[0] for post in sf.posts] == ["Lead"]


def test_a_task_rejected_for_another_reason_is_not_proof(smoke: Any, org: Any) -> None:
    path, sf, _, _ = org
    sf.create_effects.extend([DUPLICATE_VALUE, SalesforceWriteFailed(400, "INVALID_FIELD", "x")])
    code, out = run(smoke, path, sf)
    assert code == 1
    assert "Task unique key enforcement: NOT proven (INVALID_FIELD)" in out


def test_a_failed_post_check_fails(smoke: Any, org: Any) -> None:
    path, sf, _, _ = org

    def reject_but_add(*args: Any, **kwargs: Any) -> str:
        sf.records["Task"].append(dict(sf.records["Task"][0], Id="00TjV00000A1b2dUAB"))
        raise DUPLICATE_VALUE

    sf.create_effects.append(DUPLICATE_VALUE)
    original = sf.create_record
    calls = {"n": 0}

    def create(*args: Any, **kwargs: Any) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            sf.posts.append(("Task", args[1], False))
            return reject_but_add()
        return original(*args, **kwargs)

    sf.create_record = create  # type: ignore[method-assign]
    code, out = run(smoke, path, sf)
    assert code == 1 and "Post-checks: FAILED" in out


# Pre-checks stop before any write


@pytest.mark.parametrize("sobject", ["Lead", "Task"])
def test_a_key_field_that_is_not_unique_stops_before_writing(
    smoke: Any, org: Any, sobject: str
) -> None:
    path, sf, _, _ = org
    sf.unique[sobject] = False
    code, out = run(smoke, path, sf)
    assert code == 1 and "not a unique External ID" in out
    assert sf.posts == []


@pytest.mark.parametrize(
    "change",
    [
        lambda sf: sf.records["Lead"].clear(),
        lambda sf: sf.records["Lead"].append(dict(sf.records["Lead"][0])),
        lambda sf: sf.records["Task"][0].update(Id="00TjV00000A1b2dUAB"),
    ],
    ids=["missing", "two-records", "other-id"],
)
def test_records_that_do_not_match_the_actions_stop_before_writing(
    smoke: Any, org: Any, change: Any
) -> None:
    path, sf, _, _ = org
    change(sf)
    code, out = run(smoke, path, sf)
    assert code == 1 and "does not find exactly the recorded record" in out
    assert sf.posts == []


def test_wrong_or_unfinished_actions_stop_before_writing(smoke: Any, org: Any) -> None:
    path, sf, _, _ = org
    assert "is crm.create_followup_task, not crm.create_lead" in run(smoke, path, sf, 2, 1)[1]
    assert "lead action 9: not_found" in run(smoke, path, sf, 9, 2)[1]
    conn = store.connect(path)
    store.insert_proposal(conn, lead_envelope(enquiry_id="other"), actor="p", now=NOW)
    conn.close()
    assert "has status proposed" in run(smoke, path, sf, 3, 2)[1]
    assert sf.posts == []


def test_a_lookup_failure_stops(smoke: Any, org: Any) -> None:
    path, sf, _, _ = org
    sf.find_error = SalesforceAPIError(None, "TIMEOUT", "timed out")
    code, out = run(smoke, path, sf)
    assert code == 1 and "lookup failed (TIMEOUT)" in out
    assert sf.posts == []


def test_no_field_values_are_printed(smoke: Any, org: Any) -> None:
    path, sf, _, _ = org
    sf.create_effects.extend([DUPLICATE_VALUE, DUPLICATE_VALUE])
    _, out = run(smoke, path, sf)
    for text in ("Fjord", "Kari", "Nordmann", "@"):
        assert text not in out
