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

from action_factories import lead_envelope, task_envelope
from fake_crm import NOW, FakeSalesforce

ROOT = Path(__file__).resolve().parents[2]
LEAD_ID = "00QjV0000067B1hUAE"
TASK_ID = "00TjV00000A1b2cUAB"
OTHER_LEAD_ID = "00QjV0000067B1iUAE"


@pytest.fixture
def smoke(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    path = ROOT / "scripts" / "smoke_reconcile.py"
    spec = importlib.util.spec_from_file_location("smoke_reconcile", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def executed(
    conn: sqlite3.Connection, envelope: Any, record_id: str, depends_on: int | None
) -> int:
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
def setup(tmp_path: Path) -> Iterator[tuple[Path, FakeSalesforce]]:
    path = tmp_path / "leadops.db"
    conn = store.connect(path)
    lead, task = lead_envelope(), task_envelope()
    lead_row = executed(conn, lead, LEAD_ID, None)
    executed(conn, task, TASK_ID, lead_row)
    conn.close()
    sf = FakeSalesforce()
    sf.records["Lead"].append({"Id": LEAD_ID, **lead_fields(lead), "Phone": None})
    sf.records["Task"].append({"Id": TASK_ID, **task_fields(task, LEAD_ID)})
    yield path, sf


class CountingCrm:
    """Records every call so a test can prove only reads were made."""

    def __init__(self, sf: FakeSalesforce) -> None:
        self.sf = sf
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.calls.append(name)
        return getattr(self.sf, name)


def check(smoke: Any, path: Path, crm: Any, *rows: int, show: bool = False) -> tuple[int, str]:
    conn = store.open_readonly(path)
    out = io.StringIO()
    try:
        code = smoke.run(conn, smoke.ReadOnlyCrm(crm), rows or (1, 2), show, out)
    finally:
        conn.close()
    return code, out.getvalue()


def test_matching_records_pass_with_ids_and_relationship(smoke: Any, setup: Any) -> None:
    path, sf = setup
    code, out = check(smoke, path, sf)
    assert code == 0
    assert out.count("production comparison: match") == 2
    assert out.count("record ID equals the recorded result: yes") == 2
    assert f"WhoId is the Lead of action 1 ({LEAD_ID}): yes" in out
    assert "LastName: equal" in out and "Subject: equal" in out
    assert "2 of 2 actions match Salesforce" in out


def test_only_reads_are_made_and_the_database_is_unchanged(smoke: Any, setup: Any) -> None:
    path, sf = setup
    before = "\n".join(sqlite3.connect(path).iterdump())
    crm = CountingCrm(sf)
    check(smoke, path, crm)
    assert set(crm.calls) <= {"find_by_key", "query"}
    assert sf.posts == []
    assert "\n".join(sqlite3.connect(path).iterdump()) == before
    assert not hasattr(smoke.ReadOnlyCrm(sf), "create_record")


def test_a_case_only_difference_is_reported_as_normalization(smoke: Any, setup: Any) -> None:
    path, sf = setup
    sf.records["Lead"][0]["Email"] = "KARI@fjordbakeri.no"
    code, out = check(smoke, path, sf, 1)
    assert code == 1
    assert "production comparison: differs" in out
    assert "Email: normalized" in out
    assert "kari@" not in out.lower().replace("email: normalized", "")
    _, shown = check(smoke, path, sf, 1, show=True)
    assert "approved 'kari@fjordbakeri.no', Salesforce 'KARI@fjordbakeri.no'" in shown


IDN_EMAIL = "oystein.laerum@blåbærlia-regnskap.example"
IDN_EMAIL_ASCII = "oystein.laerum@xn--blbrlia-regnskap-eobt.example"


@pytest.fixture
def idn_setup(tmp_path: Path) -> Iterator[tuple[Path, FakeSalesforce]]:
    path = tmp_path / "leadops.db"
    conn = store.connect(path)
    lead = lead_envelope(email=IDN_EMAIL)
    task = task_envelope()
    lead_row = executed(conn, lead, LEAD_ID, None)
    executed(conn, task, TASK_ID, lead_row)
    conn.close()
    sf = FakeSalesforce()
    sf.records["Lead"].append({"Id": LEAD_ID, **lead_fields(lead), "Email": IDN_EMAIL_ASCII})
    sf.records["Task"].append({"Id": TASK_ID, **task_fields(task, LEAD_ID)})
    yield path, sf


def test_an_ascii_form_domain_is_reported_as_equivalent_and_passes(
    smoke: Any, idn_setup: Any
) -> None:
    path, sf = idn_setup
    code, out = check(smoke, path, sf)
    assert code == 0
    assert out.count("production comparison: match") == 2
    assert "Email: equivalent" in out
    assert "LastName: equal" in out and "Company: equal" in out
    assert "xn--" not in out and "laerum" not in out
    assert "2 of 2 actions match Salesforce" in out
    _, shown = check(smoke, path, sf, 1, show=True)
    assert f"approved {IDN_EMAIL!r}, Salesforce {IDN_EMAIL_ASCII!r}" in shown


def test_an_equivalent_email_does_not_hide_another_difference(smoke: Any, idn_setup: Any) -> None:
    path, sf = idn_setup
    sf.records["Lead"][0]["Company"] = "Somebody Else"
    code, out = check(smoke, path, sf, 1)
    assert code == 1
    assert "production comparison: differs" in out
    assert "Email: equivalent" in out and "Company: different" in out


@pytest.mark.parametrize(
    ("stored", "outcome"),
    [
        ("Oystein.laerum@xn--blbrlia-regnskap-eobt.example", "different"),
        ("oystein.laerum@blabaerlia-regnskap.example", "different"),
        (f" {IDN_EMAIL} ", "normalized"),
        ("not an address", "different"),
        (None, "different"),
    ],
)
def test_an_email_that_is_not_the_same_address_fails(
    smoke: Any, idn_setup: Any, stored: Any, outcome: str
) -> None:
    path, sf = idn_setup
    sf.records["Lead"][0]["Email"] = stored
    code, out = check(smoke, path, sf, 1)
    assert code == 1
    assert "production comparison: differs" in out
    assert f"Email: {outcome}" in out


def test_classify_separates_equal_equivalent_normalized_and_different(smoke: Any) -> None:
    assert smoke.classify("Email", IDN_EMAIL, IDN_EMAIL) == "equal"
    assert smoke.classify("Email", IDN_EMAIL, IDN_EMAIL_ASCII) == "equivalent"
    assert smoke.classify("Email", "kari@fjordbakeri.no", "KARI@fjordbakeri.no") == "normalized"
    assert smoke.classify("Email", IDN_EMAIL, "kari@fjordbakeri.no") == "different"
    assert smoke.classify("Company", IDN_EMAIL, IDN_EMAIL_ASCII) == "different"
    assert smoke.classify("Company", "Fjord Bakeri", "fjord bakeri") == "normalized"
    assert smoke.classify("FirstName", None, None) == "equal"
    assert smoke.classify("FirstName", None, "Kari") == "different"


def test_a_different_value_is_reported(smoke: Any, setup: Any) -> None:
    path, sf = setup
    sf.records["Lead"][0]["Company"] = "Somebody Else"
    code, out = check(smoke, path, sf, 1)
    assert code == 1 and "Company: different" in out


def test_a_task_linked_to_another_lead_fails(smoke: Any, setup: Any) -> None:
    path, sf = setup
    sf.records["Task"][0]["WhoId"] = OTHER_LEAD_ID
    code, out = check(smoke, path, sf, 2)
    assert code == 1
    assert "WhoId: different" in out
    assert f"WhoId is the Lead of action 1 ({LEAD_ID}): NO" in out


def test_a_record_with_another_id_fails(smoke: Any, setup: Any) -> None:
    path, sf = setup
    sf.records["Lead"][0]["Id"] = OTHER_LEAD_ID
    code, out = check(smoke, path, sf, 1)
    assert code == 1 and "record ID equals the recorded result: NO" in out


def test_missing_records_and_lookup_failures_fail(smoke: Any, setup: Any) -> None:
    path, sf = setup
    sf.records["Lead"].clear()
    code, out = check(smoke, path, sf, 1)
    assert code == 1 and "production comparison: absent" in out
    sf.find_error = RuntimeError("down")
    code, out = check(smoke, path, sf, 1)
    assert code == 1 and "Salesforce lookup failed (RuntimeError)" in out


def test_actions_that_did_not_succeed_or_do_not_exist_fail(
    smoke: Any, setup: Any, tmp_path: Path
) -> None:
    path, sf = setup
    conn = store.connect(path)
    store.insert_proposal(conn, lead_envelope(enquiry_id="other"), actor="p", now=NOW)
    conn.close()
    code, out = check(smoke, path, sf, 3, 9)
    assert code == 1
    assert "status is proposed" in out and "Action 9: FAIL (not_found)" in out


def test_the_script_needs_the_live_opt_in(smoke: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)
    assert smoke.main([]) == 2
