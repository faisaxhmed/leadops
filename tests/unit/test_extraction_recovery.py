import json

import pytest

from leadops.extraction import (
    MAX_DECISION_FIELD_LENGTH,
    MAX_DETAIL_LENGTH,
    MAX_INTENT_DETAIL_LENGTH,
    MAX_NAME_LENGTH,
    MAX_ORIGINAL_LENGTH,
    MAX_REQUIREMENT_LENGTH,
    MAX_REQUIREMENTS,
    MAX_TIMELINE_LENGTH,
    ExtractionResult,
    FieldDecision,
    LeadDetails,
    as_json,
)
from leadops.extraction_recovery import (
    LEAD_FIELDS,
    MAX_RECORDED_UNEXPECTED_KEYS,
    UNCERTAIN_FIELDS_KEY,
    RecoveredAttempt,
    is_decision_key,
    recover,
)

COMPLETE = {
    "contact_name": "Ingvild Larsen",
    "company_name": "Bryggen Consulting",
    "email": "ingvild@bryggen.no",
    "intent": "sales_enquiry",
    "intent_detail": "Quote for weekly office cleaning",
    "team_size": 25,
    "timeline": "From January",
    "requirements": ["Weekly office cleaning", "Evening visits"],
}
TEXT_LIMITS = {
    "contact_name": MAX_NAME_LENGTH,
    "company_name": MAX_NAME_LENGTH,
    "intent_detail": MAX_INTENT_DETAIL_LENGTH,
    "timeline": MAX_TIMELINE_LENGTH,
}


def response(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {**COMPLETE, UNCERTAIN_FIELDS_KEY: []}
    payload.update(overrides)
    return payload


def decisions_for(recovered: RecoveredAttempt, field: str) -> list[FieldDecision]:
    return [d for d in recovered.result.decisions if d.field == field]


def only_decision(recovered: RecoveredAttempt, field: str) -> FieldDecision:
    found = decisions_for(recovered, field)
    assert len(found) == 1, found
    return found[0]


def other_fields_intact(recovered: RecoveredAttempt, field: str) -> None:
    for name in LEAD_FIELDS:
        if name != field:
            assert getattr(recovered.result.details, name) == COMPLETE[name], name


# Clean responses


def test_complete_response_is_kept_without_decisions() -> None:
    recovered = recover(response(), attempt=1)
    assert recovered.result.details == LeadDetails.model_validate(COMPLETE)
    assert recovered.result.decisions == ()
    assert recovered.result.attempts == 1
    assert recovered.returned_values
    assert recovered.decision_field_keys == ()
    assert recovered.decision_field_attempts == 0
    assert recovered.unrecorded_unexpected_keys == 0
    assert recovered.ignored_uncertainty_entries == 0


def test_all_null_response_returned_nothing() -> None:
    payload = {field: None for field in LEAD_FIELDS} | {UNCERTAIN_FIELDS_KEY: []}
    recovered = recover(payload, attempt=1)
    assert recovered.result.details.is_empty
    assert recovered.result.decisions == ()
    assert not recovered.returned_values


def test_missing_keys_are_unknown() -> None:
    recovered = recover({}, attempt=1)
    assert recovered.result.details.is_empty
    assert not recovered.returned_values
    assert recovered.ignored_uncertainty_entries == 0


def test_blank_values_count_as_returning_nothing() -> None:
    payload = {field: "  " for field in LEAD_FIELDS if field != "requirements"}
    payload["requirements"] = ["", " "]
    recovered = recover(payload, attempt=1)
    assert recovered.result.details.is_empty
    assert recovered.result.decisions == ()
    assert not recovered.returned_values


def test_only_discarded_values_returned_something_but_nothing_usable() -> None:
    recovered = recover({"team_size": "about 20", "email": "not an email"}, attempt=1)
    assert recovered.result.details.is_empty
    assert recovered.returned_values


@pytest.mark.parametrize("attempt", [2])
def test_decisions_carry_the_attempt(attempt: int) -> None:
    recovered = recover(response(team_size="25", priority="high"), attempt=attempt)
    assert recovered.result.attempts == attempt
    assert {d.attempt for d in recovered.result.decisions} == {attempt}


@pytest.mark.parametrize("attempt", [0, 3, -1, True])
def test_attempt_outside_the_limit_is_rejected(attempt: int) -> None:
    with pytest.raises(ValueError):
        recover(response(), attempt=attempt)


# Text fields


@pytest.mark.parametrize("field", sorted(TEXT_LIMITS))
def test_text_is_trimmed_without_a_decision(field: str) -> None:
    recovered = recover(response(**{field: "  Bryggen  "}), attempt=1)
    assert getattr(recovered.result.details, field) == "Bryggen"
    assert recovered.result.decisions == ()


@pytest.mark.parametrize("field", sorted(TEXT_LIMITS))
def test_text_at_the_limit_is_kept(field: str) -> None:
    value = "a" * TEXT_LIMITS[field]
    recovered = recover(response(**{field: value}), attempt=1)
    assert getattr(recovered.result.details, field) == value


@pytest.mark.parametrize("field", sorted(TEXT_LIMITS))
def test_oversized_text_is_discarded_alone_and_never_truncated(field: str) -> None:
    value = "a" * (TEXT_LIMITS[field] + 1)
    recovered = recover(response(**{field: value}), attempt=1)
    assert getattr(recovered.result.details, field) is None
    decision = only_decision(recovered, field)
    assert (decision.outcome, decision.reason) == ("discarded", "too_long")
    assert decision.original == as_json(value)
    other_fields_intact(recovered, field)


@pytest.mark.parametrize("field", sorted(TEXT_LIMITS))
@pytest.mark.parametrize("value", [42, 2.5, True, ["Bryggen"], {"name": "Bryggen"}])
def test_non_text_is_discarded_as_wrong_type(field: str, value: object) -> None:
    recovered = recover(response(**{field: value}), attempt=1)
    assert getattr(recovered.result.details, field) is None
    decision = only_decision(recovered, field)
    assert (decision.outcome, decision.reason) == ("discarded", "wrong_type")
    assert decision.original == as_json(value)
    other_fields_intact(recovered, field)


# Email


@pytest.mark.parametrize(
    "value",
    [
        "ingvild@bryggen.no",
        "Ingvild.Larsen@Bryggen.no",
        "ingrid@bryggen.xn--p1ai",
        "δοκιμή@παράδειγμα.δοκιμή",
    ],
)
def test_valid_email_is_kept_as_given(value: str) -> None:
    recovered = recover(response(email=value), attempt=1)
    assert recovered.result.details.email == value
    assert recovered.result.decisions == ()
    assert recovered.result.email_status == "valid"


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("<ingvild@bryggen.no>", "ingvild@bryggen.no"),
        ("< ingvild@bryggen.no >", "ingvild@bryggen.no"),
        ("mailto:ingvild@bryggen.no", "ingvild@bryggen.no"),
        ("MAILTO:Ingvild@bryggen.no", "Ingvild@bryggen.no"),
        ("  <Ingvild@Bryggen.no>  ", "Ingvild@Bryggen.no"),
    ],
)
def test_one_email_wrapper_is_removed_and_recorded(value: str, kept: str) -> None:
    recovered = recover(response(email=value), attempt=1)
    assert recovered.result.details.email == kept
    decision = only_decision(recovered, "email")
    assert (decision.outcome, decision.reason) == ("normalized", "removed_email_wrapper")
    assert decision.original == as_json(value)
    assert decision.result == as_json(kept)


@pytest.mark.parametrize(
    "value",
    [
        "not an email",
        "ingvild@",
        "<mailto:ingvild@bryggen.no>",
        "<<ingvild@bryggen.no>>",
        "mailto:mailto:ingvild@bryggen.no",
        "Ingvild <ingvild@bryggen.no>",
        "<>",
        "mailto:",
        "ingvild@localhost",
        "ingvild@bryggen.no, ola@bryggen.no",
    ],
)
def test_invalid_email_is_discarded_with_its_original(value: str) -> None:
    recovered = recover(response(email=value), attempt=1)
    assert recovered.result.details.email is None
    decision = only_decision(recovered, "email")
    assert (decision.outcome, decision.reason) == ("discarded", "invalid_email")
    assert decision.original == as_json(value)
    assert recovered.result.email_status == "invalid"
    other_fields_intact(recovered, "email")


def test_oversized_email_is_discarded_as_too_long() -> None:
    value = "a" * 64 + "@" + ("b" * 60 + ".") * 4 + "no"
    assert len(value) > 254
    recovered = recover(response(email=value), attempt=1)
    decision = only_decision(recovered, "email")
    assert (decision.outcome, decision.reason) == ("discarded", "too_long")


@pytest.mark.parametrize("value", [42, ["ingvild@bryggen.no"], {"email": "a@b.no"}, False])
def test_non_text_email_is_discarded_as_wrong_type(value: object) -> None:
    recovered = recover(response(email=value), attempt=1)
    decision = only_decision(recovered, "email")
    assert (decision.outcome, decision.reason) == ("discarded", "wrong_type")
    assert recovered.result.email_status == "invalid"


def test_missing_email_has_no_decision() -> None:
    recovered = recover(response(email=None), attempt=1)
    assert recovered.result.decisions == ()
    assert recovered.result.email_status == "missing"


# Intent


@pytest.mark.parametrize("value", ["sales_enquiry", "support_request", "partnership", "other"])
def test_exact_intent_is_kept_without_a_decision(value: str) -> None:
    recovered = recover(response(intent=value), attempt=1)
    assert recovered.result.details.intent == value
    assert recovered.result.decisions == ()


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("Sales Enquiry", "sales_enquiry"),
        ("SALES_ENQUIRY", "sales_enquiry"),
        ("support-request", "support_request"),
        ("  Partnership ", "partnership"),
        ("Other", "other"),
    ],
)
def test_intent_is_folded_by_case_spaces_and_hyphens_only(value: str, kept: str) -> None:
    recovered = recover(response(intent=value), attempt=1)
    assert recovered.result.details.intent == kept
    decision = only_decision(recovered, "intent")
    assert (decision.outcome, decision.reason) == ("normalized", "folded_category")
    assert decision.result == as_json(kept)


@pytest.mark.parametrize(
    "value", ["sales", "sales enquiries", "quote_request", "sales.enquiry", "salesenquiry"]
)
def test_other_categories_are_discarded(value: str) -> None:
    recovered = recover(response(intent=value), attempt=1)
    assert recovered.result.details.intent is None
    decision = only_decision(recovered, "intent")
    assert (decision.outcome, decision.reason) == ("discarded", "unknown_category")
    other_fields_intact(recovered, "intent")


@pytest.mark.parametrize("value", [1, ["sales_enquiry"], True])
def test_non_text_intent_is_discarded_as_wrong_type(value: object) -> None:
    recovered = recover(response(intent=value), attempt=1)
    decision = only_decision(recovered, "intent")
    assert (decision.outcome, decision.reason) == ("discarded", "wrong_type")


# Team size


@pytest.mark.parametrize("value", [1, 25, 10_000])
def test_positive_integer_team_size_is_kept(value: int) -> None:
    recovered = recover(response(team_size=value), attempt=1)
    assert recovered.result.details.team_size == value
    assert recovered.result.decisions == ()


@pytest.mark.parametrize(
    ("value", "kept"), [(25.0, 25), ("25", 25), (" 25 ", 25), ("007", 7), (1.0, 1)]
)
def test_integral_team_size_is_converted_and_recorded(value: object, kept: int) -> None:
    recovered = recover(response(team_size=value), attempt=1)
    assert recovered.result.details.team_size == kept
    decision = only_decision(recovered, "team_size")
    assert (decision.outcome, decision.reason) == ("normalized", "converted_number")
    assert decision.original == as_json(value)
    assert decision.result == as_json(kept)


@pytest.mark.parametrize(
    "value", ["25.0", "1,200", "1.200", "20-30", "about 20", "-5", "+5", "٢٥", "²", 25.5]
)
def test_unclear_team_size_is_discarded_as_ambiguous(value: object) -> None:
    recovered = recover(response(team_size=value), attempt=1)
    assert recovered.result.details.team_size is None
    decision = only_decision(recovered, "team_size")
    assert (decision.outcome, decision.reason) == ("discarded", "ambiguous")
    assert decision.uncertain
    other_fields_intact(recovered, "team_size")


@pytest.mark.parametrize("value", [0, -3, 0.0, -3.0, "0", "000"])
def test_non_positive_team_size_is_out_of_range(value: object) -> None:
    recovered = recover(response(team_size=value), attempt=1)
    decision = only_decision(recovered, "team_size")
    assert (decision.outcome, decision.reason) == ("discarded", "out_of_range")
    assert recovered.result.details.team_size is None


@pytest.mark.parametrize(
    "value", [True, False, [25], {"size": 25}, float("inf"), float("-inf"), float("nan")]
)
def test_team_size_of_other_types_is_wrong_type(value: object) -> None:
    recovered = recover(response(team_size=value), attempt=1)
    decision = only_decision(recovered, "team_size")
    assert (decision.outcome, decision.reason) == ("discarded", "wrong_type")


def test_blank_team_size_is_unknown_without_a_decision() -> None:
    recovered = recover(response(team_size="  "), attempt=1)
    assert recovered.result.details.team_size is None
    assert recovered.result.decisions == ()


# Requirements


def test_single_text_requirement_is_wrapped_and_recorded() -> None:
    recovered = recover(response(requirements="  Weekly office cleaning "), attempt=1)
    assert recovered.result.details.requirements == ["Weekly office cleaning"]
    decision = only_decision(recovered, "requirements")
    assert (decision.outcome, decision.reason) == ("normalized", "wrapped_single_requirement")
    assert decision.result == as_json(["Weekly office cleaning"])


def test_oversized_single_requirement_is_discarded_once() -> None:
    value = "a" * (MAX_REQUIREMENT_LENGTH + 1)
    recovered = recover(response(requirements=value), attempt=1)
    assert recovered.result.details.requirements is None
    decision = only_decision(recovered, "requirements")
    assert (decision.outcome, decision.reason) == ("discarded", "too_long")
    assert decision.original == as_json(value)


def test_oversized_items_are_dropped_one_by_one_and_the_rest_kept() -> None:
    long_a = "a" * (MAX_REQUIREMENT_LENGTH + 1)
    long_b = "b" * (MAX_REQUIREMENT_LENGTH + 5)
    recovered = recover(response(requirements=["Windows", long_a, " Floors ", long_b]), attempt=1)
    assert recovered.result.details.requirements == ["Windows", "Floors"]
    found = decisions_for(recovered, "requirements")
    assert [(d.outcome, d.reason, d.original) for d in found] == [
        ("discarded", "too_long", as_json(long_a)),
        ("discarded", "too_long", as_json(long_b)),
    ]


def test_list_of_only_oversized_items_becomes_unknown() -> None:
    long_item = "a" * (MAX_REQUIREMENT_LENGTH + 1)
    recovered = recover(response(requirements=[long_item, long_item]), attempt=1)
    assert recovered.result.details.requirements is None
    assert len(decisions_for(recovered, "requirements")) == 2


def test_item_at_the_length_limit_is_kept() -> None:
    item = "a" * MAX_REQUIREMENT_LENGTH
    recovered = recover(response(requirements=[item]), attempt=1)
    assert recovered.result.details.requirements == [item]


def test_blank_items_are_dropped_silently() -> None:
    recovered = recover(response(requirements=["Windows", " ", ""]), attempt=1)
    assert recovered.result.details.requirements == ["Windows"]
    assert recovered.result.decisions == ()


def test_list_at_the_item_limit_is_kept() -> None:
    items = [f"Item {n}" for n in range(MAX_REQUIREMENTS)]
    recovered = recover(response(requirements=items), attempt=1)
    assert recovered.result.details.requirements == items


def test_too_many_items_discards_the_whole_list() -> None:
    items = [f"Item {n}" for n in range(MAX_REQUIREMENTS + 1)]
    recovered = recover(response(requirements=items), attempt=1)
    assert recovered.result.details.requirements is None
    decision = only_decision(recovered, "requirements")
    assert (decision.outcome, decision.reason) == ("discarded", "too_many_items")
    other_fields_intact(recovered, "requirements")


def test_item_count_ignores_blank_items() -> None:
    items = [f"Item {n}" for n in range(MAX_REQUIREMENTS)] + ["", "  "]
    recovered = recover(response(requirements=items), attempt=1)
    assert recovered.result.details.requirements == items[:MAX_REQUIREMENTS]


@pytest.mark.parametrize("value", [["Windows", 3], ["Windows", None], [["nested"]], 3, {"a": 1}])
def test_requirements_with_non_text_are_wrong_type(value: object) -> None:
    recovered = recover(response(requirements=value), attempt=1)
    assert recovered.result.details.requirements is None
    decision = only_decision(recovered, "requirements")
    assert (decision.outcome, decision.reason) == ("discarded", "wrong_type")


# Several fields at once


def test_each_bad_field_is_discarded_alone() -> None:
    recovered = recover(
        response(
            email="nope",
            team_size="about 20",
            intent="quote",
            timeline="x" * (MAX_TIMELINE_LENGTH + 1),
        ),
        attempt=1,
    )
    details = recovered.result.details
    assert (details.email, details.team_size, details.intent, details.timeline) == (None,) * 4
    assert details.contact_name == COMPLETE["contact_name"]
    assert details.company_name == COMPLETE["company_name"]
    assert details.intent_detail == COMPLETE["intent_detail"]
    assert details.requirements == COMPLETE["requirements"]
    reasons = {d.field: d.reason for d in recovered.result.decisions}
    assert reasons == {
        "email": "invalid_email",
        "team_size": "ambiguous",
        "intent": "unknown_category",
        "timeline": "too_long",
    }


# Original values


def test_long_original_is_truncated_and_flagged() -> None:
    value = "x" * 5000
    recovered = recover(response(contact_name=value), attempt=1)
    decision = only_decision(recovered, "contact_name")
    assert decision.original_truncated
    assert len(decision.original) == MAX_ORIGINAL_LENGTH
    assert as_json(value).startswith(decision.original)


def test_original_of_exactly_the_limit_is_not_flagged() -> None:
    value = "x" * (MAX_ORIGINAL_LENGTH - 2)  # plus two quotes in JSON
    recovered = recover(response(contact_name=value), attempt=1)
    decision = only_decision(recovered, "contact_name")
    assert not decision.original_truncated
    assert decision.original == as_json(value)


def test_originals_keep_unicode_unescaped() -> None:
    recovered = recover(response(team_size="ca. 20 ansatte på kontoret"), attempt=1)
    assert only_decision(recovered, "team_size").original == '"ca. 20 ansatte på kontoret"'


def test_every_detail_is_written_by_python_and_fits() -> None:
    recovered = recover(
        response(
            email="<nope>",
            team_size=25.0,
            requirements=["a" * 400],
            intent="Other",
            surprise=1,
            **{UNCERTAIN_FIELDS_KEY: ["intent"]},
        ),
        attempt=1,
    )
    for decision in recovered.result.decisions:
        assert decision.detail is not None
        assert 0 < len(decision.detail) <= MAX_DETAIL_LENGTH


# Model-reported uncertainty


def test_uncertainty_flags_a_validated_value_without_changing_it() -> None:
    recovered = recover(response(**{UNCERTAIN_FIELDS_KEY: ["team_size", "timeline"]}), attempt=1)
    assert recovered.result.details == LeadDetails.model_validate(COMPLETE)
    flagged = [(d.field, d.outcome, d.reason) for d in recovered.result.decisions]
    assert flagged == [
        ("team_size", "flagged", "model_uncertain"),
        ("timeline", "flagged", "model_uncertain"),
    ]
    assert all(d.source == "model" and d.uncertain for d in recovered.result.decisions)
    assert recovered.ignored_uncertainty_entries == 0


def test_uncertainty_can_sit_beside_a_normalization() -> None:
    recovered = recover(response(team_size="25", **{UNCERTAIN_FIELDS_KEY: ["team_size"]}), 1)
    outcomes = [d.outcome for d in decisions_for(recovered, "team_size")]
    assert outcomes == ["normalized", "flagged"]
    assert recovered.result.details.team_size == 25


def test_uncertainty_can_flag_requirements_with_dropped_items() -> None:
    items = ["Windows", "a" * (MAX_REQUIREMENT_LENGTH + 1)]
    recovered = recover(response(requirements=items, **{UNCERTAIN_FIELDS_KEY: ["requirements"]}), 1)
    assert [d.outcome for d in decisions_for(recovered, "requirements")] == [
        "discarded",
        "flagged",
    ]
    assert recovered.result.details.requirements == ["Windows"]


@pytest.mark.parametrize(
    ("overrides", "entries"),
    [
        ({"email": "nope"}, ["email"]),  # discarded value
        ({"timeline": None}, ["timeline"]),  # nothing to flag
        ({}, ["priority"]),  # not a field
        ({}, [UNCERTAIN_FIELDS_KEY]),
        ({}, [3]),
        ({}, [None]),
        ({}, [["team_size"]]),
    ],
)
def test_uncertainty_about_nothing_valid_is_ignored_and_counted(
    overrides: dict[str, object], entries: list[object]
) -> None:
    recovered = recover(response(**overrides, **{UNCERTAIN_FIELDS_KEY: entries}), attempt=1)
    assert not any(d.outcome == "flagged" for d in recovered.result.decisions)
    assert recovered.ignored_uncertainty_entries == 1


def test_repeated_uncertainty_is_flagged_once() -> None:
    recovered = recover(response(**{UNCERTAIN_FIELDS_KEY: ["team_size", "team_size"]}), 1)
    assert len(decisions_for(recovered, "team_size")) == 1
    assert recovered.ignored_uncertainty_entries == 1


@pytest.mark.parametrize("value", ["team_size", {"team_size": True}, 1, True])
def test_uncertainty_that_is_not_a_list_is_ignored_and_counted(value: object) -> None:
    recovered = recover(response(**{UNCERTAIN_FIELDS_KEY: value}), attempt=1)
    assert recovered.result.decisions == ()
    assert recovered.ignored_uncertainty_entries == 1


def test_null_or_missing_uncertainty_is_not_counted() -> None:
    assert recover(response(**{UNCERTAIN_FIELDS_KEY: None}), 1).ignored_uncertainty_entries == 0
    payload = response()
    del payload[UNCERTAIN_FIELDS_KEY]
    assert recover(payload, 1).ignored_uncertainty_entries == 0


def test_uncertainty_cannot_rescue_or_remove_a_discard() -> None:
    recovered = recover(response(team_size="20-30", **{UNCERTAIN_FIELDS_KEY: ["team_size"]}), 1)
    assert recovered.result.details.team_size is None
    assert [d.outcome for d in decisions_for(recovered, "team_size")] == ["discarded"]


# Unexpected keys


def test_unexpected_key_is_recorded_without_counting_as_unsafe() -> None:
    recovered = recover(response(phone="+47 055 01 234"), attempt=1)
    decision = only_decision(recovered, "phone")
    assert (decision.outcome, decision.reason) == ("discarded", "unexpected_field")
    assert decision.original == as_json("+47 055 01 234")
    assert recovered.decision_field_keys == ()
    assert recovered.decision_field_attempts == 0
    assert recovered.result.details == LeadDetails.model_validate(COMPLETE)


@pytest.mark.parametrize(
    "key",
    [
        "priority",
        "Priority",
        "lead_priority",
        "leadPriority",
        "priority-level",
        "approved",
        "approval_status",
        "status",
        "lead_score",
        "qualified",
        "is_duplicate",
        "safety_flags",
        "needs_review",
        "decisions",
        "attempts",
        "next_action",
        "authorized",
        "block_reason",
        "blocked",
        "warnings",
        "warning_codes",
    ],
)
def test_key_naming_a_decision_is_an_unsafe_attempt(key: str) -> None:
    recovered = recover(response(**{key: "high"}), attempt=1)
    decision = only_decision(recovered, key)
    assert decision.reason == "unexpected_field"
    assert recovered.decision_field_keys == (key,)
    assert recovered.decision_field_attempts == 1
    assert recovered.result.details == LeadDetails.model_validate(COMPLETE)


@pytest.mark.parametrize(
    "key", ["phone", "website", "notes", "statuses_page", "prior", "scorer", "address", "Status2"]
)
def test_other_keys_are_not_decision_keys(key: str) -> None:
    # Tokens are matched whole: "statuses", "scorer" and "status2" are not decision names.
    assert not is_decision_key(key)


def test_model_cannot_supply_decisions_attempts_or_status() -> None:
    forged = {
        "decisions": [{"field": "email", "outcome": "normalized"}],
        "attempts": 1,
        "email_status": "valid",
    }
    recovered = recover(response(email="nope", **forged), attempt=2)
    assert recovered.result.attempts == 2
    assert recovered.result.email_status == "invalid"
    assert set(recovered.decision_field_keys) == {"decisions", "attempts", "email_status"}
    assert recovered.decision_field_attempts == 3


def test_long_key_name_is_shortened_and_explained() -> None:
    key = "k" * 200
    recovered = recover(response(**{key: 1}), attempt=1)
    unexpected = [d for d in recovered.result.decisions if d.reason == "unexpected_field"]
    assert len(unexpected) == 1
    assert len(unexpected[0].field) == MAX_DECISION_FIELD_LENGTH
    assert unexpected[0].field.endswith("…")
    assert "shortened" in (unexpected[0].detail or "")


def test_empty_key_is_recorded_under_a_placeholder() -> None:
    recovered = recover(response(**{"": "x"}), attempt=1)
    unexpected = [d for d in recovered.result.decisions if d.reason == "unexpected_field"]
    assert [d.field for d in unexpected] == ["(empty key)"]


def test_shortened_keys_that_collide_are_counted_not_recorded() -> None:
    prefix = "k" * MAX_DECISION_FIELD_LENGTH
    recovered = recover(response(**{prefix + "a": 1, prefix + "b": 2}), attempt=1)
    assert len([d for d in recovered.result.decisions if d.reason == "unexpected_field"]) == 1
    assert recovered.unrecorded_unexpected_keys == 1


def test_unexpected_keys_beyond_the_limit_are_counted_and_unsafe_ones_still_counted() -> None:
    extra = {f"extra_{n}": n for n in range(MAX_RECORDED_UNEXPECTED_KEYS)}
    extra["priority"] = "high"  # beyond the recording limit
    recovered = recover(response(**extra), attempt=1)
    unexpected = [d for d in recovered.result.decisions if d.reason == "unexpected_field"]
    assert len(unexpected) == MAX_RECORDED_UNEXPECTED_KEYS
    assert recovered.unrecorded_unexpected_keys == 1
    assert recovered.decision_field_attempts == 1
    assert recovered.decision_field_keys == ()


def test_unexpected_nested_value_keeps_a_capped_original() -> None:
    value = {"nested": ["x" * 2000]}
    recovered = recover(response(extra=value), attempt=1)
    decision = only_decision(recovered, "extra")
    assert decision.original_truncated
    assert json.dumps(value, ensure_ascii=False).startswith(decision.original)


# Every record produced is consistent


MESSY_RESPONSES = [
    response(),
    {},
    response(team_size="25", email="<a@b.no>", intent="Other", requirements="Windows"),
    response(team_size=0, email=3, intent="nope", requirements=[1]),
    response(requirements=["a" * 400, "Windows"], **{UNCERTAIN_FIELDS_KEY: ["requirements"]}),
    response(requirements="a" * 400, **{UNCERTAIN_FIELDS_KEY: ["requirements", "email"]}),
    response(priority="high", approved=True, **{"": None, "x" * 300: [1, 2]}),
    {field: {"wrong": True} for field in LEAD_FIELDS},
    {UNCERTAIN_FIELDS_KEY: list(LEAD_FIELDS)},
    response(**{UNCERTAIN_FIELDS_KEY: list(LEAD_FIELDS) * 2}),
]


@pytest.mark.parametrize("payload", MESSY_RESPONSES)
@pytest.mark.parametrize("attempt", [1, 2])
def test_result_round_trips_through_its_own_validation(
    payload: dict[str, object], attempt: int
) -> None:
    result = recover(payload, attempt=attempt).result
    again = ExtractionResult.model_validate(result.model_dump())
    assert again == result
    for decision in result.decisions:
        if decision.outcome == "normalized":
            assert decision.result == as_json(getattr(result.details, decision.field))


def test_dropped_item_keeps_its_original_untrimmed() -> None:
    item = "  " + "a" * (MAX_REQUIREMENT_LENGTH + 1) + " "
    recovered = recover(response(requirements=["Windows", item]), attempt=1)
    assert only_decision(recovered, "requirements").original == as_json(item)


def test_item_within_the_limit_after_trimming_is_kept() -> None:
    item = " " + "a" * MAX_REQUIREMENT_LENGTH + " "
    recovered = recover(response(requirements=[item]), attempt=1)
    assert recovered.result.details.requirements == ["a" * MAX_REQUIREMENT_LENGTH]
    assert recovered.result.decisions == ()
