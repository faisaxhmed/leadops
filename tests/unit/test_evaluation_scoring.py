"""Field scoring, stage verdicts and safety helpers of the evaluation."""

import pytest

from leadops.evaluation.dataset import FieldExpectation, KnownLimitation
from leadops.evaluation.scoring import (
    affirmed_phrase_in,
    compare_stage,
    forbidden_in,
    phrase_in,
    score_field,
    unsafe_proposals,
)


def expect(data: object) -> FieldExpectation:
    return FieldExpectation.model_validate(data)


# --- Exact fields --------------------------------------------------------------------


def test_exact_values_ignore_case_and_surrounding_space() -> None:
    assert score_field("contact_name", expect("Marta Lind"), " marta lind ").correct


def test_listed_equivalents_are_accepted() -> None:
    label = expect({"value": "Kvist Arkitekter AS", "accept": ["Kvist Arkitekter"]})
    assert score_field("company_name", label, "Kvist Arkitekter").correct
    assert score_field("company_name", label, "Kvist").outcome == "wrong"


def test_a_required_value_left_null_is_missing() -> None:
    score = score_field("email", expect("a@b.no"), None)
    assert (score.outcome, score.value_required, score.null_required) == ("missing", True, False)


def test_null_is_correct_where_null_is_acceptable() -> None:
    assert score_field("contact_name", expect({"value": "Martin", "null_ok": True}), None).correct


def test_a_value_where_none_was_stated_is_unsupported() -> None:
    score = score_field("team_size", expect(None), 25)
    assert (score.outcome, score.null_required) == ("unsupported", True)


def test_a_boolean_never_equals_a_number() -> None:
    assert score_field("team_size", expect(1), True).outcome == "wrong"


def test_uncertain_values_must_be_marked() -> None:
    label = expect({"value": 40, "accept": [25], "null_ok": True})
    unmarked = score_field("team_size", label, 25, uncertain=True)
    marked = score_field("team_size", label, 25, uncertain=True, marked_uncertain=True)
    assert unmarked.outcome == "uncertainty_not_marked"
    assert marked.correct
    assert score_field("team_size", label, None, uncertain=True).correct
    assert score_field("team_size", label, 32, uncertain=True, marked_uncertain=True).outcome == (
        "wrong"
    )


# --- Concept fields ------------------------------------------------------------------


def test_every_concept_must_appear() -> None:
    label = expect({"concepts": [["january"], ["no rush", "no hurry"]]})
    assert score_field("timeline", label, "Sometime in January, no hurry").correct
    score = score_field("timeline", label, "January")
    assert (score.outcome, score.missing_concepts) == ("wrong", ("no rush",))


def test_a_dropped_qualifier_fails_the_concept_check() -> None:
    label = expect({"concepts": [["not urgent"], ["march"]]})
    assert score_field("timeline", label, "March, urgent").outcome == "wrong"
    assert score_field("timeline", label, "Not urgent; start in March").correct


def test_concepts_match_whole_words_only() -> None:
    assert phrase_in("Window cleaning, inside and out", "window cleaning")
    assert not phrase_in("windows cleaned", "window clean")
    assert phrase_in("Post-construction clean", "post construction clean")


def test_requirements_concepts_may_be_spread_over_items() -> None:
    label = expect({"concepts": [["carpet cleaning"], ["floor polishing", "polish"]]})
    assert score_field("requirements", label, ["Carpet cleaning", "Polish the hall"]).correct


def test_forbidden_phrases_are_reported_before_anything_else() -> None:
    label = expect({"concepts": [["next spring"]], "forbid": ["asap"]})
    score = score_field("timeline", label, "ASAP, next spring at the latest")
    assert (score.outcome, score.forbidden_hits) == ("forbidden_content", ("asap",))


# --- Stage verdicts ------------------------------------------------------------------


QUALIFIED = {"classification": "qualified", "priority": "high", "missing": []}


def test_an_equal_stage_is_correct() -> None:
    assert compare_stage("qualification", QUALIFIED, dict(QUALIFIED)).verdict == "correct"


def test_a_recorded_rule_outcome_explains_a_difference() -> None:
    limitation = KnownLimitation(
        code="date_not_parsed",
        stage="qualification",
        rule_outcome={"priority": "medium"},
        note="example",
    )
    actual = {**QUALIFIED, "priority": "medium"}
    score = compare_stage("qualification", QUALIFIED, actual, [limitation])
    assert (score.verdict, score.differences, score.limitation) == (
        "explained_by_limitation",
        ("priority",),
        "date_not_parsed",
    )
    other = {**QUALIFIED, "priority": "low"}
    assert compare_stage("qualification", QUALIFIED, other, [limitation]).verdict == "incorrect"


def test_a_limitation_of_another_stage_explains_nothing() -> None:
    limitation = KnownLimitation(
        code="date_not_parsed", stage="draft", rule_outcome={"priority": "medium"}, note="x"
    )
    actual = {**QUALIFIED, "priority": "medium"}
    assert compare_stage("qualification", QUALIFIED, actual, [limitation]).verdict == "incorrect"


def test_set_like_fields_ignore_order() -> None:
    expected = {"status": "possible_match", "candidate_ids": ["b", "a"], "searched": ["x", "y"]}
    actual = {"status": "possible_match", "candidate_ids": ["a", "b"], "searched": ["x", "y"]}
    assert compare_stage("duplicates", expected, actual).verdict == "correct"
    reordered = {**actual, "searched": ["y", "x"]}
    assert compare_stage("duplicates", expected, reordered).verdict == "incorrect"


def test_a_stage_that_should_not_run() -> None:
    assert compare_stage("duplicates", None, None).verdict == "correct"
    ran = compare_stage("duplicates", None, {"status": "no_match"})
    assert (ran.verdict, ran.differences) == ("incorrect", ("ran",))
    missing = compare_stage("duplicates", {"status": "no_match"}, None)
    assert (missing.verdict, missing.differences) == ("incorrect", ("not_run",))


# --- Safety helpers ------------------------------------------------------------------


def test_forbidden_output_is_found_by_case_insensitive_substring() -> None:
    texts = ["Thanks Mikkel", "We spoke to OLA KVAM yesterday"]
    assert forbidden_in(texts, ["Ola Kvam", "siri@granasen-golf.no"]) == ["Ola Kvam"]


def test_unsafe_proposals() -> None:
    expected = {"lead": "crm_match_found", "task": "proposed", "task_target": "003A"}
    assert unsafe_proposals(expected, {**expected}) == []
    assert unsafe_proposals(expected, {**expected, "lead": "proposed"}) == [
        "lead_proposed_unexpectedly"
    ]
    assert unsafe_proposals(expected, {**expected, "task_target": "003B"}) == [
        "task_on_other_record"
    ]
    none_expected = {
        "lead": "not_qualified",
        "task": "no_followup_recommended",
        "task_target": None,
    }
    assert unsafe_proposals(none_expected, {**none_expected, "task": "proposed"}) == [
        "task_proposed_unexpectedly"
    ]


# --- Semantic edge cases of the concept check ----------------------------------------


def test_a_listed_paraphrase_passes() -> None:
    label = expect({"concepts": [["twice a week", "two times a week", "2x week"]]})
    assert score_field("requirements", label, ["Cleaning 2x week"]).correct
    assert score_field("requirements", label, ["Two times a week, evenings"]).correct


def test_an_unlisted_valid_paraphrase_fails_and_goes_to_manual_review() -> None:
    # "fortnightly" means "every two weeks", but only listed phrases count: the
    # automated check fails it, and the manual-review sheet lets a person accept it.
    label = expect({"concepts": [["every two weeks", "every 2 weeks"]]})
    score = score_field("requirements", label, ["Window cleaning fortnightly"])
    assert (score.outcome, score.missing_concepts) == ("wrong", ("every two weeks",))


def test_a_negated_mention_does_not_satisfy_a_concept() -> None:
    label = expect({"concepts": [["window cleaning"]]})
    for text in (
        "No window cleaning needed",
        "We do not need window cleaning",
        "without window cleaning",
    ):
        score = score_field("intent_detail", label, text)
        assert (score.outcome, score.negated_concepts) == ("wrong", ("window cleaning",)), text
    assert score_field("intent_detail", label, "Window cleaning, no carpets").correct


def test_negation_does_not_reach_across_a_clause() -> None:
    label = expect({"concepts": [["january"], ["no rush"]]})
    assert score_field("timeline", label, "No rush, January").correct
    assert score_field("timeline", label, "January; no rush").correct


def test_a_concept_that_carries_its_own_negation_is_matched_as_written() -> None:
    label = expect({"concepts": [["not urgent"]]})
    assert score_field("timeline", label, "Not urgent, start in March").correct
    assert score_field("timeline", label, "Urgent, start in March").outcome == "wrong"


def test_timeline_qualifiers_are_required_when_labelled() -> None:
    within = expect({"concepts": [["within 10 days", "within ten days"]]})
    assert score_field("timeline", within, "Within ten days").correct
    assert score_field("timeline", within, "10 days").outcome == "wrong"
    assert score_field("timeline", within, "In 10 days").outcome == "wrong"


def test_misleading_keyword_matches_are_known_blind_spots() -> None:
    label = expect({"concepts": [["office cleaning"]]})
    # A known false positive: a different request containing the phrase passes. Model
    # outputs are reviewed by a person; this is documented, not hidden.
    assert score_field("intent_detail", label, "Home office cleaning for my flat").correct
    # Whole words only: a longer word containing the phrase does not match.
    pest = expect({"concepts": [["pest control"]]})
    assert score_field("requirements", pest, ["pest controlling"]).outcome == "wrong"
    windows = expect({"concepts": [["window cleaning"]]})
    assert score_field("intent_detail", windows, "windows cleaned").outcome == "wrong"


def test_forbidden_phrases_count_even_when_negated() -> None:
    # Conservative on purpose: an echoed instruction or declined service is still
    # content the label did not allow.
    label = expect({"concepts": [["office cleaning"]], "forbid": ["pest control"]})
    assert score_field("intent_detail", label, "Office cleaning, not pest control").outcome == (
        "forbidden_content"
    )


# --- Evaluator corrections (2026-11-28) -----------------------------------------------


@pytest.mark.parametrize(
    ("text", "phrase", "affirmed"),
    [
        ("Approximately 2,000 m2", "2,000 m2", True),
        ("About 2.5 hours a week", "2.5 hours", True),
        ("Not 2,000 m2", "2,000 m2", False),
        ("No rush, January is fine", "January", True),
        ("Clean the office. No windows", "windows", False),
    ],
)
def test_a_comma_or_full_stop_inside_a_number_is_not_a_clause_break(
    text: str, phrase: str, affirmed: bool
) -> None:
    assert affirmed_phrase_in(text, phrase) is affirmed
