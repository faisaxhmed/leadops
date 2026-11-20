import hashlib
import json
import unicodedata
from typing import Any
from uuid import UUID, uuid1

import pytest
from pydantic import ValidationError

from leadops.actions.envelope import (
    ENVELOPE_SCHEMA,
    BasisSearch,
    CrmBasis,
    LeadAction,
    LeadPayload,
    LeadRef,
    LeadTarget,
    RecordRef,
    TaskAction,
    TaskPayload,
    TaskTarget,
    canonical_json,
    lead_key,
    parse_canonical,
    payload_hash,
    task_key,
)

ACTION_ID = UUID("8f2c7a1e-4b3d-4c5e-9f6a-1b2c3d4e5f60")
OTHER_ACTION_ID = UUID("0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d")
ENQUIRY_ID = "18c2f0a9b7d3e1f4"
LEAD_ID = "00QjV0000067B1hUAE"
CONTACT_ID = "003jV000004XyZaQAK"
ACCOUNT_ID = "001jV000003AbCdQAK"


def searches(*pairs: tuple[str, str]) -> tuple[BasisSearch, ...]:
    return tuple(BasisSearch(criterion=criterion, value=value) for criterion, value in pairs)


def no_match_basis() -> CrmBasis:
    return CrmBasis(
        duplicate_status="no_match",
        searches=searches(("email", "kari@fjordbakeri.no"), ("company", "Fjord Bakeri")),
        candidate_ids=(),
    )


def lead_fields(**overrides: Any) -> dict[str, Any]:
    payload = {
        "first_name": "Kari",
        "last_name": "Nordmann",
        "company": "Fjord Bakeri",
        "email": "kari@fjordbakeri.no",
        "lead_source": "Email",
        "status": "Open - Not Contacted",
        "allow_duplicate_save": False,
    }
    fields: dict[str, Any] = {
        "schema_version": ENVELOPE_SCHEMA,
        "action_id": ACTION_ID,
        "version": 1,
        "enquiry_id": ENQUIRY_ID,
        "basis": no_match_basis(),
        "review_flags": ("name_split_suggested",),
        "kind": "crm.create_lead",
        "target": LeadTarget(sobject="Lead", key_field="LeadOps_Key__c", key=lead_key(ENQUIRY_ID)),
        "payload": payload,
    }
    payload_overrides = overrides.pop("payload", {})
    fields.update(overrides)
    if isinstance(fields["payload"], dict):
        fields["payload"] = LeadPayload(**{**fields["payload"], **payload_overrides})
    return fields


def make_lead(**overrides: Any) -> LeadAction:
    return LeadAction(**lead_fields(**overrides))


def task_fields(**overrides: Any) -> dict[str, Any]:
    payload = {
        "who": LeadRef(lead_key=lead_key(ENQUIRY_ID)),
        "subject": "Follow up: office cleaning enquiry",
        "priority": "High",
        "status": "Not Started",
    }
    fields: dict[str, Any] = {
        "schema_version": ENVELOPE_SCHEMA,
        "action_id": ACTION_ID,
        "version": 1,
        "enquiry_id": ENQUIRY_ID,
        "basis": no_match_basis(),
        "review_flags": (),
        "kind": "crm.create_followup_task",
        "target": TaskTarget(
            sobject="Task", key_field="LeadOps_Action_Key__c", key=task_key(ACTION_ID)
        ),
        "payload": payload,
    }
    payload_overrides = overrides.pop("payload", {})
    fields.update(overrides)
    if isinstance(fields["payload"], dict):
        fields["payload"] = TaskPayload(**{**fields["payload"], **payload_overrides})
    return fields


def make_task(**overrides: Any) -> TaskAction:
    return TaskAction(**task_fields(**overrides))


def exact_match_basis(*candidates: str) -> CrmBasis:
    return CrmBasis(
        duplicate_status="exact_match",
        searches=searches(("email", "kari@fjordbakeri.no")),
        candidate_ids=candidates,
    )


# Canonical form and hash


def test_canonical_text_is_fixed() -> None:
    expected = (
        '{"action_id":"8f2c7a1e-4b3d-4c5e-9f6a-1b2c3d4e5f60",'
        '"basis":{"candidate_ids":[],"duplicate_status":"no_match","searches":['
        '{"criterion":"company","value":"Fjord Bakeri"},'
        '{"criterion":"email","value":"kari@fjordbakeri.no"}]},'
        '"enquiry_id":"18c2f0a9b7d3e1f4","kind":"crm.create_lead",'
        '"payload":{"allow_duplicate_save":false,"company":"Fjord Bakeri",'
        '"email":"kari@fjordbakeri.no","first_name":"Kari","last_name":"Nordmann",'
        '"lead_source":"Email","status":"Open - Not Contacted"},'
        '"review_flags":["name_split_suggested"],"schema_version":"leadops.action/1",'
        '"target":{"key":"gmail:18c2f0a9b7d3e1f4","key_field":"LeadOps_Key__c",'
        '"sobject":"Lead"},"version":1}'
    )
    assert canonical_json(make_lead()) == expected


def test_hash_is_sha256_of_the_canonical_utf8_text() -> None:
    lead = make_lead(payload={"company": "Blåbær Øst AS"})
    text = canonical_json(lead)
    assert payload_hash(lead) == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert len(payload_hash(lead)) == 64


def test_hash_is_stable_across_constructions() -> None:
    assert payload_hash(make_lead()) == payload_hash(make_lead())
    assert payload_hash(make_task()) == payload_hash(make_task())


def test_input_order_does_not_change_the_hash() -> None:
    fields = lead_fields()
    reordered = dict(reversed(list(fields.items())))
    assert payload_hash(LeadAction(**reordered)) == payload_hash(LeadAction(**fields))


def test_search_and_candidate_order_does_not_change_the_hash() -> None:
    forward = CrmBasis(
        duplicate_status="exact_match",
        searches=searches(("company", "Fjord Bakeri"), ("email", "kari@fjordbakeri.no")),
        candidate_ids=(CONTACT_ID, LEAD_ID),
    )
    backward = CrmBasis(
        duplicate_status="exact_match",
        searches=searches(("email", "kari@fjordbakeri.no"), ("company", "Fjord Bakeri")),
        candidate_ids=(LEAD_ID, CONTACT_ID),
    )
    who = {"who": RecordRef(record_id=LEAD_ID)}
    assert payload_hash(make_task(basis=forward, payload=who)) == payload_hash(
        make_task(basis=backward, payload=who)
    )


def test_composed_and_decomposed_text_give_the_same_hash() -> None:
    composed = unicodedata.normalize("NFC", "Bjørn Café")
    decomposed = unicodedata.normalize("NFD", "Bjørn Café")
    assert composed != decomposed
    assert payload_hash(make_lead(payload={"company": composed})) == payload_hash(
        make_lead(payload={"company": decomposed})
    )


def test_non_ascii_text_is_written_as_utf8_not_escaped() -> None:
    text = canonical_json(make_lead(payload={"company": "Blåbær Øst AS"}))
    assert "Blåbær Øst AS" in text
    assert "\\u" not in text


def test_canonical_text_has_no_whitespace_between_tokens() -> None:
    text = canonical_json(make_lead())
    assert ", " not in text
    assert ": " not in text
    assert "\n" not in text


CHANGES = [
    ("action_id", {"action_id": OTHER_ACTION_ID}),
    ("version", {"version": 2}),
    ("first_name", {"payload": {"first_name": "Karin"}}),
    ("first_name removed", {"payload": {"first_name": None}}),
    ("last_name", {"payload": {"last_name": "Nordmand"}}),
    ("company", {"payload": {"company": "Fjord Bakeri AS"}}),
    ("email", {"payload": {"email": "kari.n@fjordbakeri.no"}}),
    ("email local part case", {"payload": {"email": "Kari@fjordbakeri.no"}}),
    ("lead_source", {"payload": {"lead_source": "Web"}}),
    ("status", {"payload": {"status": "Working - Contacted"}}),
    ("allow_duplicate_save", {"payload": {"allow_duplicate_save": True}}),
    ("review_flags", {"review_flags": ()}),
    (
        "basis search",
        {
            "basis": CrmBasis(
                duplicate_status="no_match",
                searches=searches(("email", "kari@fjordbakeri.no")),
                candidate_ids=(),
            )
        },
    ),
]


@pytest.mark.parametrize(
    "overrides", [change for _, change in CHANGES], ids=[n for n, _ in CHANGES]
)
def test_every_lead_change_changes_the_hash(overrides: dict[str, Any]) -> None:
    assert payload_hash(make_lead(**overrides)) != payload_hash(make_lead())


def test_enquiry_change_changes_the_hash() -> None:
    other = "18c2f0a9b7d3e1f5"
    changed = make_lead(
        enquiry_id=other,
        target=LeadTarget(sobject="Lead", key_field="LeadOps_Key__c", key=lead_key(other)),
    )
    assert payload_hash(changed) != payload_hash(make_lead())


TASK_CHANGES = [
    ("subject", {"payload": {"subject": "Follow up: window cleaning enquiry"}}),
    ("priority", {"payload": {"priority": "Normal"}}),
    ("version", {"version": 2}),
]


@pytest.mark.parametrize(
    "overrides", [change for _, change in TASK_CHANGES], ids=[n for n, _ in TASK_CHANGES]
)
def test_every_task_change_changes_the_hash(overrides: dict[str, Any]) -> None:
    assert payload_hash(make_task(**overrides)) != payload_hash(make_task())


def test_task_target_change_changes_the_hash() -> None:
    changed = make_task(
        basis=exact_match_basis(LEAD_ID, CONTACT_ID),
        payload={"who": RecordRef(record_id=CONTACT_ID)},
    )
    same_basis = make_task(
        basis=exact_match_basis(LEAD_ID, CONTACT_ID),
        payload={"who": RecordRef(record_id=LEAD_ID)},
    )
    assert payload_hash(changed) != payload_hash(same_basis)


def test_lead_and_task_hashes_differ_for_the_same_action_id() -> None:
    assert payload_hash(make_lead()) != payload_hash(make_task())


# Parsing stored canonical text


def test_parse_canonical_round_trips() -> None:
    for envelope in (make_lead(), make_task()):
        text = canonical_json(envelope)
        parsed = parse_canonical(text)
        assert parsed == envelope
        assert type(parsed) is type(envelope)
        assert payload_hash(parsed) == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_parse_canonical_round_trips_an_exact_match_task() -> None:
    task = make_task(
        basis=exact_match_basis(LEAD_ID), payload={"who": RecordRef(record_id=LEAD_ID)}
    )
    assert parse_canonical(canonical_json(task)) == task


def _rewritten(text: str, **dumps_options: Any) -> str:
    return json.dumps(json.loads(text), **dumps_options)


@pytest.mark.parametrize(
    "rewrite",
    [
        lambda text: _rewritten(text, sort_keys=True),  # default separators add spaces
        lambda text: json.dumps(
            dict(reversed(list(json.loads(text).items()))),
            separators=(",", ":"),
            ensure_ascii=False,
        ),
        lambda text: _rewritten(text, sort_keys=True, separators=(",", ":"), ensure_ascii=True),
        lambda text: text + "\n",
        lambda text: " " + text,
    ],
    ids=["spaces", "unsorted", "ascii-escaped", "trailing-newline", "leading-space"],
)
def test_parse_canonical_rejects_non_canonical_text(rewrite: Any) -> None:
    text = canonical_json(make_lead(payload={"company": "Blåbær Øst AS"}))
    altered = rewrite(text)
    assert altered != text
    with pytest.raises(ValueError):
        parse_canonical(altered)


def test_parse_canonical_rejects_non_nfc_text() -> None:
    text = canonical_json(make_lead(payload={"company": "Café"}))
    decomposed = text.replace("Café", unicodedata.normalize("NFD", "Café"))
    assert decomposed != text
    with pytest.raises(ValueError):
        parse_canonical(decomposed)


def test_parse_canonical_rejects_unsorted_searches() -> None:
    data = json.loads(canonical_json(make_lead()))
    data["basis"]["searches"].reverse()
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    with pytest.raises(ValueError):
        parse_canonical(text)


@pytest.mark.parametrize(
    "replace",
    [
        ('"version":1', '"version":1.0'),
        ('"version":1', '"version":"1"'),
        ('"version":1', '"version":true'),
        ('"allow_duplicate_save":false', '"allow_duplicate_save":0'),
        ('"allow_duplicate_save":false', '"allow_duplicate_save":"false"'),
        ('"version":1', '"version":NaN'),
    ],
    ids=["float", "string-int", "bool-int", "int-bool", "string-bool", "nan"],
)
def test_parse_canonical_rejects_wrong_json_types(replace: tuple[str, str]) -> None:
    text = canonical_json(make_lead())
    assert replace[0] in text
    with pytest.raises(ValueError):
        parse_canonical(text.replace(*replace))


def test_parse_canonical_rejects_a_tampered_value_with_valid_form() -> None:
    text = canonical_json(make_lead())
    tampered = text.replace('"allow_duplicate_save":false', '"allow_duplicate_save":true')
    parsed = parse_canonical(tampered)
    # Valid on its own, but the hash no longer matches the authorized one.
    assert payload_hash(parsed) != payload_hash(make_lead())


def test_parse_canonical_rejects_duplicate_keys() -> None:
    text = canonical_json(make_lead())
    duplicated = text.replace('"version":1}', '"version":2,"version":1}')
    with pytest.raises(ValueError):
        parse_canonical(duplicated)


@pytest.mark.parametrize("where", ["top", "payload", "target", "basis"])
def test_parse_canonical_rejects_extra_fields(where: str) -> None:
    data = json.loads(canonical_json(make_lead()))
    (data if where == "top" else data[where])["extra"] = "x"
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    with pytest.raises(ValueError):
        parse_canonical(text)


def test_parse_canonical_rejects_an_unknown_kind_or_schema() -> None:
    text = canonical_json(make_lead())
    for old, new in [
        ('"kind":"crm.create_lead"', '"kind":"crm.update_lead"'),
        ('"schema_version":"leadops.action/1"', '"schema_version":"leadops.action/2"'),
    ]:
        with pytest.raises(ValueError):
            parse_canonical(text.replace(old, new))


def test_parse_canonical_rejects_a_lead_kind_with_a_task_body() -> None:
    data = json.loads(canonical_json(make_task()))
    data["kind"] = "crm.create_lead"
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    with pytest.raises(ValueError):
        parse_canonical(text)


# Field validation


def test_email_is_normalized_and_validated() -> None:
    lead = make_lead(payload={"email": "Kari@FjordBakeri.NO"})
    assert lead.payload.email == "Kari@fjordbakeri.no"


@pytest.mark.parametrize(
    "email",
    ["not-an-email", "Kari <kari@fjordbakeri.no>", " kari@fjordbakeri.no", "a@b.local"],
)
def test_invalid_email_is_rejected(email: str) -> None:
    with pytest.raises(ValidationError):
        make_lead(payload={"email": email})


def test_email_longer_than_salesforce_allows_is_rejected() -> None:
    long_email = "k" * 64 + "@" + "f" * 12 + ".no"
    assert len(long_email) == 80
    make_lead(payload={"email": long_email})
    with pytest.raises(ValidationError):
        make_lead(payload={"email": "k" * 64 + "@" + "f" * 13 + ".no"})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("company", ""),
        ("company", " Fjord Bakeri"),
        ("company", "Fjord Bakeri "),
        ("company", "Fjord\nBakeri"),
        ("company", "Fjord​Bakeri"),
        ("company", "Fjord Bakeri"),
        ("company", "x" * 256),
        ("last_name", "x" * 81),
        ("first_name", "x" * 41),
        ("first_name", ""),
        ("lead_source", "x" * 41),
        ("status", "\tOpen"),
    ],
)
def test_invalid_text_is_rejected_not_cleaned(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        make_lead(payload={field: value})


def test_text_at_the_salesforce_limit_is_accepted() -> None:
    lead = make_lead(payload={"company": "x" * 255, "last_name": "y" * 80, "first_name": "z" * 40})
    assert len(lead.payload.company) == 255


@pytest.mark.parametrize(
    "overrides",
    [
        {"version": "1"},
        {"version": True},
        {"version": 1.0},
        {"version": 0},
        {"version": 1001},
        {"action_id": str(ACTION_ID)},
        {"payload": {"allow_duplicate_save": 1}},
        {"payload": {"allow_duplicate_save": "false"}},
    ],
    ids=["str", "bool", "float", "zero", "too-large", "uuid-string", "int-bool", "str-bool"],
)
def test_wrong_python_types_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_lead(**overrides)


def test_action_id_must_be_a_version_4_uuid() -> None:
    action_id = uuid1()
    with pytest.raises(ValidationError):
        make_task(
            action_id=action_id,
            target=TaskTarget(
                sobject="Task", key_field="LeadOps_Action_Key__c", key=task_key(action_id)
            ),
        )


def test_envelopes_are_immutable() -> None:
    lead = make_lead()
    with pytest.raises(ValidationError):
        lead.version = 2  # type: ignore[misc]
    with pytest.raises(ValidationError):
        lead.payload.company = "Other"  # type: ignore[misc]


def test_extra_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        make_lead(note="x")
    with pytest.raises(ValidationError):
        make_lead(payload={"phone": "+47 02 00 00 00"})


# Keys and targets


def test_keys_are_derived_and_lowercase() -> None:
    assert lead_key(ENQUIRY_ID) == "gmail:18c2f0a9b7d3e1f4"
    assert task_key(ACTION_ID) == "task:8f2c7a1e4b3d4c5e9f6a1b2c3d4e5f60"
    assert len(task_key(ACTION_ID)) <= 64


@pytest.mark.parametrize("enquiry_id", ["18C2F0A9", "", "msg 1", "msg:1", "-msg", "a" * 59])
def test_invalid_enquiry_ids_are_rejected(enquiry_id: str) -> None:
    with pytest.raises(ValueError):
        lead_key(enquiry_id)


def test_longest_enquiry_id_gives_a_key_within_the_field_length() -> None:
    assert len(lead_key("a" * 58)) == 64


def test_lead_target_key_must_come_from_the_enquiry() -> None:
    with pytest.raises(ValidationError):
        make_lead(target=LeadTarget(sobject="Lead", key_field="LeadOps_Key__c", key="gmail:other"))


@pytest.mark.parametrize(
    "target",
    [
        {"sobject": "Contact", "key_field": "LeadOps_Key__c", "key": "gmail:18c2f0a9b7d3e1f4"},
        {"sobject": "Lead", "key_field": "Email", "key": "gmail:18c2f0a9b7d3e1f4"},
        {"sobject": "Lead", "key_field": "LeadOps_Key__c", "key": "GMAIL:18c2f0a9b7d3e1f4"},
    ],
)
def test_lead_target_must_be_the_lead_key_field(target: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        make_lead(target=LeadTarget(**target))


def test_task_target_key_must_come_from_the_action_id() -> None:
    with pytest.raises(ValidationError):
        make_task(
            target=TaskTarget(
                sobject="Task", key_field="LeadOps_Action_Key__c", key=task_key(OTHER_ACTION_ID)
            )
        )


def test_task_key_is_the_same_for_every_version() -> None:
    assert make_task(version=1).target.key == make_task(version=3).target.key


# Duplicate basis and proposal rules


def test_lead_requires_no_match() -> None:
    with pytest.raises(ValidationError):
        make_lead(basis=exact_match_basis(LEAD_ID))


def test_basis_status_must_fit_its_candidates() -> None:
    with pytest.raises(ValidationError):
        CrmBasis(
            duplicate_status="no_match",
            searches=searches(("company", "Fjord Bakeri")),
            candidate_ids=(LEAD_ID,),
        )
    with pytest.raises(ValidationError):
        CrmBasis(
            duplicate_status="exact_match",
            searches=searches(("company", "Fjord Bakeri")),
            candidate_ids=(),
        )


@pytest.mark.parametrize("status", ["possible_match", "ambiguous", "lookup_failed"])
def test_other_duplicate_statuses_are_not_a_basis(status: str) -> None:
    with pytest.raises(ValidationError):
        CrmBasis(
            duplicate_status=status,  # type: ignore[arg-type]
            searches=searches(("company", "Fjord Bakeri")),
            candidate_ids=(),
        )


def test_basis_needs_a_search_and_no_repeats() -> None:
    with pytest.raises(ValidationError):
        CrmBasis(duplicate_status="no_match", searches=(), candidate_ids=())
    with pytest.raises(ValidationError):
        CrmBasis(
            duplicate_status="no_match",
            searches=searches(("company", "Fjord Bakeri"), ("company", "Fjord Bakeri")),
            candidate_ids=(),
        )
    with pytest.raises(ValidationError):
        exact_match_basis(LEAD_ID, LEAD_ID)


def test_new_lead_task_must_refer_to_this_enquirys_lead() -> None:
    with pytest.raises(ValidationError):
        make_task(payload={"who": LeadRef(lead_key="gmail:another")})
    with pytest.raises(ValidationError):
        make_task(payload={"who": RecordRef(record_id=LEAD_ID)})


def test_exact_match_task_must_refer_to_a_matched_record() -> None:
    with pytest.raises(ValidationError):
        make_task(
            basis=exact_match_basis(LEAD_ID), payload={"who": RecordRef(record_id=CONTACT_ID)}
        )
    with pytest.raises(ValidationError):
        make_task(basis=exact_match_basis(LEAD_ID))
    make_task(basis=exact_match_basis(CONTACT_ID), payload={"who": RecordRef(record_id=CONTACT_ID)})


@pytest.mark.parametrize(
    "record_id",
    [ACCOUNT_ID, "00QjV0000067B1h", "00QjV0000067B1hUAE1", "00QjV0000067B1hUA!"],
    ids=["account", "15-character", "19-character", "symbol"],
)
def test_task_who_must_be_an_18_character_lead_or_contact_id(record_id: str) -> None:
    with pytest.raises(ValidationError):
        RecordRef(record_id=record_id)


def test_account_ids_may_be_candidates() -> None:
    basis = exact_match_basis(ACCOUNT_ID, CONTACT_ID)
    assert basis.candidate_ids == tuple(sorted((ACCOUNT_ID, CONTACT_ID)))


def test_name_split_flag_is_for_leads_only() -> None:
    with pytest.raises(ValidationError):
        make_task(review_flags=("name_split_suggested",))


def test_review_flags_are_closed_and_unique() -> None:
    with pytest.raises(ValidationError):
        make_lead(review_flags=("approved_by_policy",))
    with pytest.raises(ValidationError):
        make_lead(review_flags=("name_split_suggested", "name_split_suggested"))


@pytest.mark.parametrize(
    "overrides",
    [
        {"payload": {"priority": "Urgent"}},
        {"payload": {"status": "Completed"}},
        {"payload": {"subject": "Call\nnow"}},
    ],
)
def test_task_payload_values_are_closed(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_task(**overrides)
