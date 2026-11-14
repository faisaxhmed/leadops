import json

import pytest
from pydantic import ValidationError

from leadops.email_address import MAX_EMAIL_LENGTH
from leadops.extraction import (
    MAX_DECISION_FIELD_LENGTH,
    MAX_DETAIL_LENGTH,
    MAX_EXTRACTION_ATTEMPTS,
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
from leadops.integrations.gmail_adapter import RawEmail

FIELDS = {
    "contact_name",
    "company_name",
    "email",
    "intent",
    "intent_detail",
    "team_size",
    "timeline",
    "requirements",
}
TEXT_FIELDS = ["contact_name", "company_name", "intent_detail", "timeline"]
TEXT_LIMITS = {
    "contact_name": MAX_NAME_LENGTH,
    "company_name": MAX_NAME_LENGTH,
    "intent_detail": MAX_INTENT_DETAIL_LENGTH,
    "timeline": MAX_TIMELINE_LENGTH,
}
INTENTS = ["sales_enquiry", "support_request", "partnership", "other"]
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
NORMALIZE_REASONS = [
    "converted_number",
    "removed_email_wrapper",
    "wrapped_single_requirement",
    "folded_category",
]
DISCARD_REASONS = [
    "wrong_type",
    "too_long",
    "too_many_items",
    "out_of_range",
    "unknown_category",
    "invalid_email",
    "ambiguous",
    "unexpected_field",
]


def rejected(**raw: object) -> list[str]:
    with pytest.raises(ValidationError) as info:
        LeadDetails(**raw)
    return [error["type"] for error in info.value.errors()]


def decision(**overrides: object) -> FieldDecision:
    values: dict[str, object] = {
        "field": "email",
        "attempt": 1,
        "outcome": "discarded",
        "reason": "invalid_email",
        "original": '"ingvild at bryggen"',
    }
    return FieldDecision(**{**values, **overrides})


def result(details: dict[str, object] | None = None, *decisions: FieldDecision, attempts: int = 1):
    return ExtractionResult(
        details=LeadDetails(**(details or {})), decisions=decisions, attempts=attempts
    )


def inconsistent(details: dict[str, object] | None, *decisions: FieldDecision, attempts: int = 1):
    with pytest.raises(ValidationError):
        result(details, *decisions, attempts=attempts)


# Fields and unknown values


def test_fields_are_exactly_the_extracted_lead_details() -> None:
    assert set(LeadDetails.model_fields) == FIELDS


def test_every_field_defaults_to_unknown() -> None:
    assert LeadDetails().model_dump() == dict.fromkeys(FIELDS)


def test_complete_model_output_is_parsed() -> None:
    details = LeadDetails.model_validate_json(json.dumps(COMPLETE))

    assert details.model_dump() == COMPLETE
    assert not details.is_empty


def test_explicit_nulls_stay_unknown() -> None:
    details = LeadDetails.model_validate_json(json.dumps(dict.fromkeys(FIELDS)))

    assert details.model_dump() == dict.fromkeys(FIELDS)


@pytest.mark.parametrize("field", sorted(FIELDS))
def test_each_field_validates_on_its_own(field: str) -> None:
    assert getattr(LeadDetails.model_validate({field: COMPLETE[field]}), field) == COMPLETE[field]


@pytest.mark.parametrize("field", [*TEXT_FIELDS, "email", "intent"])
@pytest.mark.parametrize("blank", ["", "   ", "\n\t"])
def test_blank_text_is_unknown(field: str, blank: str) -> None:
    assert getattr(LeadDetails(**{field: blank}), field) is None


@pytest.mark.parametrize("field", [*TEXT_FIELDS, "email"])
def test_text_is_trimmed(field: str) -> None:
    assert getattr(LeadDetails(**{field: "  ingvild@bryggen.no \n"}), field) == (
        "ingvild@bryggen.no"
    )


@pytest.mark.parametrize("field", [*TEXT_FIELDS, "email"])
@pytest.mark.parametrize("value", [42, ["Bryggen"], {"name": "Bryggen"}])
def test_text_fields_reject_non_text(field: str, value: object) -> None:
    rejected(**{field: value})


# Empty extractions


def test_empty_extraction_is_identified() -> None:
    assert LeadDetails().is_empty


def test_extraction_of_only_blank_values_is_empty() -> None:
    details = LeadDetails(
        contact_name=" ",
        company_name="",
        email="\n",
        intent="",
        intent_detail=" ",
        timeline=" ",
        requirements=["  "],
    )

    assert details.is_empty


@pytest.mark.parametrize("field", sorted(FIELDS))
def test_any_single_value_makes_extraction_non_empty(field: str) -> None:
    assert not LeadDetails(**{field: COMPLETE[field]}).is_empty


# Email in LeadDetails


@pytest.mark.parametrize(
    "email",
    [
        "ingvild@bryggen.no",
        "Ingvild.Larsen@Bryggen-Consulting.NO",
        "Øystein.Ås@Blåbær.NO",
        "пользователь@пример.рф",
        "åse@bryggen.no",
    ],
)
def test_valid_email_is_kept_exactly_as_given(email: str) -> None:
    assert LeadDetails(email=email).email == email


@pytest.mark.parametrize(
    "email",
    [
        "ingvild at bryggen.no",
        "ingvild@bryggen",
        "in..gvild@bryggen.no",
        "ingvild@-bryggen.no",
        "ingvild@bryggen.no\r\nBcc: x@y.no",
        "<ingvild@bryggen.no>",
        "mailto:ingvild@bryggen.no",
        "Ingvild <ingvild@bryggen.no>",
        "ingvild@bryggen.local",
    ],
)
def test_malformed_email_is_rejected(email: str) -> None:
    assert rejected(email=email) == ["value_error"]


def test_oversized_email_is_rejected() -> None:
    email = "a" * 64 + "@" + ".".join(["b" * 61] * 3) + ".norw"

    assert len(email) == MAX_EMAIL_LENGTH + 1
    assert rejected(email=email)


# Intent


@pytest.mark.parametrize("intent", INTENTS)
def test_general_intents_are_accepted(intent: str) -> None:
    assert LeadDetails(intent=intent).intent == intent


@pytest.mark.parametrize(
    "intent",
    [
        "quote_request",
        "demo_request",
        "service_enquiry",
        "Sales_Enquiry",
        "sales enquiry",
        "complaint",
        "unknown",
        1,
    ],
)
def test_other_intents_are_rejected(intent: object) -> None:
    assert rejected(intent=intent)


def test_intent_detail_is_independent_of_intent() -> None:
    details = LeadDetails(intent_detail="Wants a demo of the booking portal")

    assert details.intent is None
    assert details.intent_detail == "Wants a demo of the booking portal"


# Team size


@pytest.mark.parametrize("size", [1, 25, 10_000])
def test_positive_team_size_is_accepted(size: int) -> None:
    assert LeadDetails(team_size=size).team_size == size


@pytest.mark.parametrize("size", [0, -1])
def test_non_positive_team_size_is_rejected(size: int) -> None:
    assert rejected(team_size=size) == ["greater_than"]


@pytest.mark.parametrize("size", [True, False, "25", 25.0, 2.5, "about 20"])
def test_team_size_must_be_an_integer(size: object) -> None:
    rejected(team_size=size)


@pytest.mark.parametrize("raw", ["true", '"25"', "25.0", "2.5", "0", "-3"])
def test_team_size_from_model_json_must_be_a_positive_integer(raw: str) -> None:
    with pytest.raises(ValidationError):
        LeadDetails.model_validate_json(f'{{"team_size": {raw}}}')


# Text limits


@pytest.mark.parametrize("field, limit", TEXT_LIMITS.items())
def test_text_at_limit_is_accepted(field: str, limit: int) -> None:
    assert getattr(LeadDetails(**{field: "a" * limit}), field) == "a" * limit


@pytest.mark.parametrize("field, limit", TEXT_LIMITS.items())
def test_oversized_text_is_rejected_not_truncated(field: str, limit: int) -> None:
    assert rejected(**{field: "a" * (limit + 1)}) == ["string_too_long"]


def test_limit_applies_after_trimming() -> None:
    value = "  " + "a" * MAX_NAME_LENGTH + "  "

    assert LeadDetails(company_name=value).company_name == "a" * MAX_NAME_LENGTH


# Requirements


def test_requirements_keep_order_and_are_trimmed() -> None:
    details = LeadDetails(requirements=["  Weekly cleaning ", "Evening visits"])

    assert details.requirements == ["Weekly cleaning", "Evening visits"]


def test_blank_requirements_are_dropped() -> None:
    assert LeadDetails(requirements=["", "Windows", "  "]).requirements == ["Windows"]


@pytest.mark.parametrize("value", [[], [""], [" ", "\n"]])
def test_no_requirements_is_unknown(value: list[str]) -> None:
    assert LeadDetails(requirements=value).requirements is None


def test_requirement_count_at_limit_is_accepted() -> None:
    items = [f"Item {number}" for number in range(MAX_REQUIREMENTS)]

    assert LeadDetails(requirements=items).requirements == items


def test_too_many_requirements_are_rejected() -> None:
    items = [f"Item {number}" for number in range(MAX_REQUIREMENTS + 1)]

    assert rejected(requirements=items) == ["too_long"]


def test_oversized_requirement_is_rejected_not_truncated() -> None:
    assert rejected(requirements=["a" * (MAX_REQUIREMENT_LENGTH + 1)]) == ["string_too_long"]


def test_requirement_at_limit_is_accepted() -> None:
    item = "a" * MAX_REQUIREMENT_LENGTH

    assert LeadDetails(requirements=[item]).requirements == [item]


@pytest.mark.parametrize("value", ["Weekly cleaning", [1], [None], [["nested"]]])
def test_requirements_must_be_a_list_of_text(value: object) -> None:
    rejected(requirements=value)


# Extra fields and immutability


@pytest.mark.parametrize(
    "field",
    [
        "gmail_id",
        "thread_id",
        "rfc_message_id",
        "from_address",
        "subject",
        "received_at",
        "body_text",
        "sender_email",
        "priority",
        "requirement",
        "decisions",
        "attempts",
        "email_status",
        "uncertain_fields",
        "details",
    ],
)
def test_extra_fields_are_rejected(field: str) -> None:
    assert rejected(**{field: "x"}) == ["extra_forbidden"]


def test_extra_fields_in_model_json_are_rejected() -> None:
    with pytest.raises(ValidationError):
        LeadDetails.model_validate_json('{"company_name": "Bryggen", "priority": "high"}')


def test_details_are_immutable() -> None:
    details = LeadDetails(team_size=5)

    with pytest.raises(ValidationError):
        details.team_size = 6  # type: ignore[misc]


# Separation from Gmail metadata


def test_no_field_is_shared_with_gmail_metadata() -> None:
    assert not FIELDS & set(RawEmail.model_fields)


def test_sender_address_is_not_used_when_no_email_was_extracted() -> None:
    extraction = result({"contact_name": "Ingvild Larsen"})

    assert extraction.details.email is None
    assert extraction.email_status == "missing"


# FieldDecision: fields and per-record rules


def test_decision_keeps_original_and_detail() -> None:
    recorded = decision(detail="An email address cannot have two periods in a row.")

    assert recorded.original == '"ingvild at bryggen"'
    assert recorded.original_truncated is False
    assert recorded.result is None
    assert recorded.detail == "An email address cannot have two periods in a row."


@pytest.mark.parametrize("reason", NORMALIZE_REASONS)
def test_normalize_reasons_need_normalized_outcome(reason: str) -> None:
    assert decision(outcome="normalized", reason=reason, result='"x"').reason == reason
    with pytest.raises(ValidationError):
        decision(outcome="discarded", reason=reason)
    with pytest.raises(ValidationError):
        decision(outcome="flagged", reason=reason)


@pytest.mark.parametrize("reason", DISCARD_REASONS)
def test_discard_reasons_need_discarded_outcome(reason: str) -> None:
    assert decision(reason=reason).reason == reason
    with pytest.raises(ValidationError):
        decision(outcome="normalized", reason=reason, result='"x"')
    with pytest.raises(ValidationError):
        decision(outcome="flagged", reason=reason)


def test_model_uncertain_needs_flagged_outcome() -> None:
    assert decision(outcome="flagged", reason="model_uncertain").outcome == "flagged"
    with pytest.raises(ValidationError):
        decision(outcome="discarded", reason="model_uncertain")
    with pytest.raises(ValidationError):
        decision(outcome="normalized", reason="model_uncertain", result='"x"')


@pytest.mark.parametrize("reason", ["looks fine", "valid", "model_says_ok", ""])
def test_free_text_reasons_are_rejected(reason: str) -> None:
    with pytest.raises(ValidationError):
        decision(reason=reason)


@pytest.mark.parametrize("outcome", ["accepted", "approved", "kept"])
def test_other_outcomes_are_rejected(outcome: str) -> None:
    with pytest.raises(ValidationError):
        decision(outcome=outcome)


def test_normalized_decision_requires_result() -> None:
    with pytest.raises(ValidationError):
        decision(outcome="normalized", reason="removed_email_wrapper")


@pytest.mark.parametrize(
    "outcome, reason", [("discarded", "invalid_email"), ("flagged", "model_uncertain")]
)
def test_only_normalized_decisions_have_a_result(outcome: str, reason: str) -> None:
    with pytest.raises(ValidationError):
        decision(outcome=outcome, reason=reason, result='"ingvild@bryggen.no"')


def test_truncated_original_must_be_at_maximum_length() -> None:
    assert decision(original="a" * MAX_ORIGINAL_LENGTH, original_truncated=True)
    with pytest.raises(ValidationError):
        decision(original="a" * 10, original_truncated=True)


def test_oversized_original_is_rejected() -> None:
    with pytest.raises(ValidationError):
        decision(original="a" * (MAX_ORIGINAL_LENGTH + 1))


@pytest.mark.parametrize("detail", ["", "a" * (MAX_DETAIL_LENGTH + 1)])
def test_detail_is_bounded(detail: str) -> None:
    with pytest.raises(ValidationError):
        decision(detail=detail)


@pytest.mark.parametrize("field", ["", "a" * (MAX_DECISION_FIELD_LENGTH + 1)])
def test_decision_field_name_is_bounded(field: str) -> None:
    with pytest.raises(ValidationError):
        decision(field=field)


@pytest.mark.parametrize("attempt", [0, MAX_EXTRACTION_ATTEMPTS + 1, True, "1", 1.0])
def test_decision_attempt_must_be_a_valid_integer(attempt: object) -> None:
    with pytest.raises(ValidationError):
        decision(attempt=attempt)


@pytest.mark.parametrize("value", [1, "true"])
def test_original_truncated_must_be_a_boolean(value: object) -> None:
    with pytest.raises(ValidationError):
        decision(original="a" * MAX_ORIGINAL_LENGTH, original_truncated=value)


@pytest.mark.parametrize("field", ["source", "uncertain", "severity"])
def test_decision_rejects_supplied_derived_values(field: str) -> None:
    with pytest.raises(ValidationError) as info:
        decision(**{field: "model"})
    assert info.value.errors()[0]["type"] == "extra_forbidden"


def test_decision_is_immutable() -> None:
    recorded = decision()

    with pytest.raises(ValidationError):
        recorded.outcome = "normalized"  # type: ignore[misc]


# FieldDecision: source and uncertainty


@pytest.mark.parametrize(
    "outcome, reason, source, uncertain",
    [
        ("normalized", "converted_number", "python", False),
        ("discarded", "invalid_email", "python", False),
        ("discarded", "too_long", "python", False),
        ("discarded", "ambiguous", "python", True),
        ("flagged", "model_uncertain", "model", True),
    ],
)
def test_source_and_uncertainty_follow_from_the_reason(
    outcome: str, reason: str, source: str, uncertain: bool
) -> None:
    result_value = '"x"' if outcome == "normalized" else None
    recorded = decision(outcome=outcome, reason=reason, result=result_value)

    assert recorded.source == source
    assert recorded.uncertain is uncertain


# ExtractionResult: consistency between decisions and details


def test_invalid_email_is_kept_in_a_decision_not_in_details() -> None:
    extraction = result({"contact_name": "Ingvild Larsen"}, decision())

    assert extraction.details.email is None
    assert extraction.email_status == "invalid"
    assert extraction.decisions[0].original == '"ingvild at bryggen"'


def test_valid_email_status() -> None:
    assert result({"email": "ingvild@bryggen.no"}).email_status == "valid"


def test_normalized_email_keeps_result_and_original() -> None:
    extraction = result(
        {"email": "ingvild@bryggen.no"},
        decision(
            outcome="normalized",
            reason="removed_email_wrapper",
            original='"<ingvild@bryggen.no>"',
            result=as_json("ingvild@bryggen.no"),
        ),
    )

    assert extraction.email_status == "valid"
    assert extraction.decisions[0].result == '"ingvild@bryggen.no"'


def test_decision_on_another_field_leaves_email_missing() -> None:
    extraction = result(
        None, decision(field="team_size", reason="ambiguous", original='"about 20"')
    )

    assert extraction.email_status == "missing"


def test_valid_fields_are_kept_alongside_discarded_ones() -> None:
    extraction = result(
        {"company_name": "Bryggen Consulting", "team_size": 25},
        decision(),
        decision(field="timeline", reason="too_long", original=as_json("a" * 300)),
    )

    assert extraction.details.company_name == "Bryggen Consulting"
    assert extraction.details.team_size == 25
    assert len(extraction.decisions) == 2


def test_flagged_value_is_kept() -> None:
    extraction = result(
        {"team_size": 20},
        decision(field="team_size", outcome="flagged", reason="model_uncertain", original="20"),
    )

    assert extraction.details.team_size == 20
    assert extraction.decisions[0].source == "model"


def test_normalized_and_flagged_on_the_same_field_are_allowed() -> None:
    extraction = result(
        {"team_size": 25},
        decision(
            field="team_size",
            outcome="normalized",
            reason="converted_number",
            original='"25"',
            result="25",
        ),
        decision(field="team_size", outcome="flagged", reason="model_uncertain", original='"25"'),
    )

    assert len(extraction.decisions) == 2


def test_decisions_from_an_earlier_attempt_are_rejected() -> None:
    inconsistent(None, decision(attempt=1), attempts=2)


def test_decisions_from_the_final_attempt_are_accepted() -> None:
    assert result(None, decision(attempt=2), attempts=2).attempts == 2


def test_decision_attempt_cannot_exceed_result_attempts() -> None:
    inconsistent(None, decision(attempt=2), attempts=1)


def test_unexpected_field_must_name_an_unknown_field() -> None:
    accepted = result(
        None, decision(field="priority", reason="unexpected_field", original='"high"')
    )
    assert accepted.decisions[0].field == "priority"
    inconsistent(None, decision(field="company_name", reason="unexpected_field"))


def test_unknown_field_needs_unexpected_field_reason() -> None:
    inconsistent(None, decision(field="priority", reason="wrong_type"))


def test_discarded_field_must_be_empty() -> None:
    inconsistent({"email": "ingvild@bryggen.no"}, decision())


@pytest.mark.parametrize(
    "outcome, reason, result_value",
    [("normalized", "converted_number", "25"), ("flagged", "model_uncertain", None)],
)
def test_normalized_or_flagged_field_must_hold_a_value(
    outcome: str, reason: str, result_value: str | None
) -> None:
    inconsistent(
        None,
        decision(
            field="team_size", outcome=outcome, reason=reason, original='"25"', result=result_value
        ),
    )


def test_model_cannot_flag_a_discarded_value() -> None:
    inconsistent(
        None,
        decision(),
        decision(outcome="flagged", reason="model_uncertain"),
    )


def test_normalized_result_must_equal_the_kept_value() -> None:
    inconsistent(
        {"team_size": 26},
        decision(
            field="team_size",
            outcome="normalized",
            reason="converted_number",
            original='"25"',
            result="25",
        ),
    )


def test_normalized_requirements_result_equals_the_kept_list() -> None:
    extraction = result(
        {"requirements": ["Weekly cleaning"]},
        decision(
            field="requirements",
            outcome="normalized",
            reason="wrapped_single_requirement",
            original='"Weekly cleaning"',
            result=as_json(["Weekly cleaning"]),
        ),
    )

    assert extraction.details.requirements == ["Weekly cleaning"]


def test_duplicate_decisions_for_a_field_are_rejected() -> None:
    inconsistent(None, decision(), decision(original='"other"'))


def test_oversized_requirement_items_can_be_dropped_from_a_kept_list() -> None:
    extraction = result(
        {"requirements": ["Windows"]},
        decision(field="requirements", reason="too_long", original=as_json("a" * 301)),
        decision(field="requirements", reason="too_long", original=as_json("b" * 400)),
    )

    assert extraction.details.requirements == ["Windows"]
    assert len(extraction.decisions) == 2


@pytest.mark.parametrize("reason", ["too_many_items", "wrong_type"])
def test_other_requirement_discards_need_an_empty_field(reason: str) -> None:
    inconsistent(
        {"requirements": ["Windows"]},
        decision(field="requirements", reason=reason, original="[]"),
    )


# ExtractionResult: fields


def test_result_defaults() -> None:
    extraction = result()

    assert extraction.decisions == ()
    assert extraction.attempts == 1


@pytest.mark.parametrize("attempts", [0, MAX_EXTRACTION_ATTEMPTS + 1, True, "1", 1.0])
def test_attempts_outside_limit_or_not_integer_are_rejected(attempts: object) -> None:
    with pytest.raises(ValidationError):
        ExtractionResult(details=LeadDetails(), attempts=attempts)


@pytest.mark.parametrize("field", ["email_status", "needs_review", "approved", "priority"])
def test_result_rejects_supplied_statuses(field: str) -> None:
    with pytest.raises(ValidationError) as info:
        ExtractionResult(details=LeadDetails(), **{field: "valid"})
    assert info.value.errors()[0]["type"] == "extra_forbidden"


def test_derived_values_are_not_dumped() -> None:
    extraction = result(
        {"email": "ingvild@bryggen.no"}, decision(field="team_size", reason="ambiguous")
    )

    assert set(extraction.model_dump()) == {"details", "decisions", "attempts"}
    assert "source" not in extraction.model_dump()["decisions"][0]


def test_result_round_trips_through_json() -> None:
    extraction = result(
        {**COMPLETE, "timeline": None},
        decision(
            field="team_size",
            attempt=2,
            outcome="normalized",
            reason="converted_number",
            original="25.0",
            result="25",
        ),
        decision(
            field="team_size",
            attempt=2,
            outcome="flagged",
            reason="model_uncertain",
            original="25.0",
        ),
        decision(field="timeline", attempt=2, reason="too_long", original=as_json("a" * 300)),
        attempts=2,
    )

    assert ExtractionResult.model_validate_json(extraction.model_dump_json()) == extraction


def test_result_is_immutable() -> None:
    extraction = result()

    with pytest.raises(ValidationError):
        extraction.attempts = 2  # type: ignore[misc]


def test_as_json_keeps_unicode() -> None:
    assert as_json("Øystein") == '"Øystein"'


# ExtractionResult: combinations of outcomes on the same field

NORMALIZED_SIZE = {
    "field": "team_size",
    "outcome": "normalized",
    "reason": "converted_number",
    "original": '"25"',
    "result": "25",
}
DISCARDED_SIZE = {"field": "team_size", "reason": "ambiguous", "original": '"about 25"'}
FLAGGED_SIZE = {
    "field": "team_size",
    "outcome": "flagged",
    "reason": "model_uncertain",
    "original": "25",
}


@pytest.mark.parametrize("details", [{"team_size": 25}, None])
@pytest.mark.parametrize("kept", [NORMALIZED_SIZE, FLAGGED_SIZE])
def test_field_cannot_be_both_kept_and_discarded(
    details: dict[str, object] | None, kept: dict[str, object]
) -> None:
    inconsistent(details, decision(**kept), decision(**DISCARDED_SIZE))


def test_field_cannot_be_flagged_twice() -> None:
    inconsistent({"team_size": 25}, decision(**FLAGGED_SIZE), decision(**FLAGGED_SIZE))


def item_discard(length: int = MAX_REQUIREMENT_LENGTH + 1) -> FieldDecision:
    return decision(field="requirements", reason="too_long", original=as_json("a" * length))


def wrapped(items: list[str]) -> FieldDecision:
    return decision(
        field="requirements",
        outcome="normalized",
        reason="wrapped_single_requirement",
        original=as_json(items[0]),
        result=as_json(items),
    )


def test_all_requirement_items_can_be_dropped() -> None:
    assert result(None, item_discard(), item_discard()).details.requirements is None


def test_dropped_items_and_too_many_items_can_both_be_recorded() -> None:
    extraction = result(
        None,
        item_discard(),
        decision(field="requirements", reason="too_many_items", original="[]"),
    )

    assert len(extraction.decisions) == 2


def test_requirements_can_be_flagged_after_items_were_dropped() -> None:
    extraction = result(
        {"requirements": ["Windows"]},
        item_discard(),
        decision(field="requirements", outcome="flagged", reason="model_uncertain"),
    )

    assert extraction.decisions[1].source == "model"


def test_requirements_cannot_be_flagged_when_the_list_was_discarded() -> None:
    inconsistent(
        None,
        item_discard(),
        decision(field="requirements", outcome="flagged", reason="model_uncertain"),
    )


def test_wrapped_requirement_is_kept_as_one_item() -> None:
    assert result({"requirements": ["Windows"]}, wrapped(["Windows"])).details.requirements == [
        "Windows"
    ]


def test_wrapped_requirement_cannot_keep_several_items() -> None:
    inconsistent({"requirements": ["Windows", "Floors"]}, wrapped(["Windows", "Floors"]))


def test_wrapped_requirement_cannot_sit_beside_a_dropped_item() -> None:
    inconsistent({"requirements": ["Windows"]}, wrapped(["Windows"]), item_discard())


def test_dropped_wrapped_requirement_is_recorded_as_a_discard_only() -> None:
    extraction = result(None, item_discard())

    assert extraction.details.requirements is None
    inconsistent(None, wrapped(["a" * (MAX_REQUIREMENT_LENGTH + 1)]), item_discard())


def test_same_unexpected_key_cannot_be_recorded_twice() -> None:
    unexpected = decision(field="priority", reason="unexpected_field", original='"high"')

    inconsistent(None, unexpected, unexpected)


def test_converted_number_on_team_size_is_accepted() -> None:
    assert result({"team_size": 25}, decision(**NORMALIZED_SIZE)).details.team_size == 25


def test_folded_category_on_intent_is_accepted() -> None:
    extraction = result(
        {"intent": "sales_enquiry"},
        decision(
            field="intent",
            outcome="normalized",
            reason="folded_category",
            original='"Sales Enquiry"',
            result='"sales_enquiry"',
        ),
    )

    assert extraction.details.intent == "sales_enquiry"


@pytest.mark.parametrize(
    "field, reason",
    [
        ("email", "invalid_email"),
        ("intent", "unknown_category"),
        ("requirements", "too_many_items"),
        ("team_size", "out_of_range"),
        *[
            (field, "too_long")
            for field in [
                "contact_name",
                "company_name",
                "email",
                "intent_detail",
                "timeline",
                "requirements",
            ]
        ],
        *[(field, reason) for field in sorted(FIELDS) for reason in ["wrong_type", "ambiguous"]],
    ],
)
def test_discard_reason_on_a_compatible_field_is_accepted(field: str, reason: str) -> None:
    assert result(None, decision(field=field, reason=reason)).decisions[0].field == field


@pytest.mark.parametrize("field", sorted(FIELDS))
def test_model_uncertainty_can_flag_any_field(field: str) -> None:
    extraction = result(
        {field: COMPLETE[field]},
        decision(field=field, outcome="flagged", reason="model_uncertain"),
    )

    assert extraction.decisions[0].source == "model"


@pytest.mark.parametrize(
    "field, value, reason",
    [
        ("company_name", "25", "converted_number"),
        ("team_size", 25, "removed_email_wrapper"),
        ("email", "ingvild@bryggen.no", "wrapped_single_requirement"),
        ("timeline", "other", "folded_category"),
    ],
)
def test_normalize_reason_on_another_field_is_rejected(
    field: str, value: object, reason: str
) -> None:
    inconsistent(
        {field: value},
        decision(
            field=field,
            outcome="normalized",
            reason=reason,
            original=as_json(value),
            result=as_json(value),
        ),
    )


@pytest.mark.parametrize(
    "field, reason",
    [
        ("contact_name", "invalid_email"),
        ("team_size", "invalid_email"),
        ("email", "unknown_category"),
        ("timeline", "too_many_items"),
        ("company_name", "out_of_range"),
        ("intent", "too_long"),
        ("team_size", "too_long"),
    ],
)
def test_discard_reason_on_another_field_is_rejected(field: str, reason: str) -> None:
    inconsistent(None, decision(field=field, reason=reason))


def test_requirement_item_discards_still_work_with_field_checks() -> None:
    extraction = result({"requirements": ["Windows"]}, item_discard(), item_discard())

    assert extraction.details.requirements == ["Windows"]


def test_different_unexpected_keys_are_recorded_separately() -> None:
    extraction = result(
        None,
        decision(field="priority", reason="unexpected_field", original='"high"'),
        decision(field="approved", reason="unexpected_field", original="true"),
    )

    assert [item.field for item in extraction.decisions] == ["priority", "approved"]
