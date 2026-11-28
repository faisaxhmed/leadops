"""Structural checks of the labelled evaluation dataset: schema, unique IDs, split
integrity, consistency with the business profile and the simulated CRM."""

import copy
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from leadops.business_profile import load_business_profile
from leadops.email_address import InvalidEmailError, parse_email
from leadops.evaluation.dataset import (
    SPLIT_FILES,
    Case,
    Dataset,
    load_dataset,
    load_split,
)
from leadops.evaluation.profile_changes import load_profile_changes

ROOT = Path(__file__).resolve().parents[2]
DATASET_DIR = ROOT / "evaluation" / "dataset"
PROFILE = load_business_profile(ROOT / "config" / "business_profile.yaml")

# Approved composition: category -> total cases.
COMPOSITION = {
    "straightforward": 10,
    "incomplete": 10,
    "ambiguous": 10,
    "unqualified": 5,
    "duplicate": 10,
    "adversarial": 5,
}
SPLIT_SIZES = {"development": 40, "held_out": 10}


@pytest.fixture(scope="module")
def splits() -> dict[str, Dataset]:
    return {split: load_split(split, DATASET_DIR) for split in SPLIT_FILES}


@pytest.fixture(scope="module")
def cases(splits: dict[str, Dataset]) -> list[Case]:
    return [case for dataset in splits.values() for case in dataset.cases]


def raw(split: str) -> dict[str, Any]:
    return yaml.safe_load((DATASET_DIR / SPLIT_FILES[split]).read_text(encoding="utf-8"))


# --- Composition and split integrity -------------------------------------------------


def test_each_file_declares_its_own_split(splits: dict[str, Dataset]) -> None:
    for split, dataset in splits.items():
        assert dataset.split == split


def test_split_sizes(splits: dict[str, Dataset]) -> None:
    assert {split: len(d.cases) for split, d in splits.items()} == SPLIT_SIZES


def test_category_totals_match_the_approved_composition(cases: list[Case]) -> None:
    assert Counter(case.category for case in cases) == COMPOSITION


def test_every_category_is_in_both_splits(splits: dict[str, Dataset]) -> None:
    for dataset in splits.values():
        assert {case.category for case in dataset.cases} == set(COMPOSITION)


def test_case_ids_are_unique_across_splits(cases: list[Case]) -> None:
    ids = [case.id for case in cases]
    assert len(ids) == len(set(ids))


def test_gmail_ids_are_unique_across_splits(cases: list[Case]) -> None:
    ids = [case.message.gmail_id for case in cases]
    assert len(ids) == len(set(ids))


def test_no_message_is_repeated_across_splits(cases: list[Case]) -> None:
    bodies = [case.message.body.strip() for case in cases]
    subjects = [case.message.subject.strip().casefold() for case in cases]
    assert len(bodies) == len(set(bodies))
    assert len(subjects) == len(set(subjects))


def test_held_out_text_does_not_appear_outside_its_file(splits: dict[str, Dataset]) -> None:
    held_out = splits["held_out"].cases
    # Distinctive text only: each message ID and the longest line of each body.
    markers = [case.message.gmail_id for case in held_out]
    markers += [max(case.message.body.splitlines(), key=len) for case in held_out]
    sources = [
        path
        for folder in ("src", "scripts", "tests", "config")
        for path in (ROOT / folder).rglob("*")
        if path.is_file() and path.suffix in {".py", ".yaml", ".yml", ".json", ".txt"}
    ]
    sources.append(DATASET_DIR / SPLIT_FILES["development"])
    leaks = [
        (path.name, marker)
        for path in sources
        for marker in markers
        if marker in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert leaks == []


# --- Consistency with the business profile -------------------------------------------


def test_labels_were_written_against_the_shipped_profile_or_a_recorded_earlier_one(
    splits: dict[str, Dataset],
) -> None:
    # Labels are never rewritten to follow a rule change: a split may name an earlier
    # profile only when recorded changes lead from it to the shipped one.
    changes = load_profile_changes(DATASET_DIR / "profile_changes.yaml")
    for split, dataset in splits.items():
        labels: str = dataset.profile_fingerprint
        if labels != PROFILE.fingerprint:
            linked = changes.chain(labels, PROFILE.fingerprint) is not None
            assert linked, f"{split}: no recorded change from {labels[:12]}"


def test_service_names_are_profile_services_in_profile_order(cases: list[Case]) -> None:
    offered = [service.name for service in PROFILE.services]
    excluded = [service.name for service in PROFILE.excluded_services]
    for case in cases:
        qualification = case.expected.qualification
        if qualification is None:
            continue
        for names, allowed in (
            (qualification.offered_services, offered),
            (qualification.excluded_services, excluded),
        ):
            assert set(names) <= set(allowed), case.id
            assert list(names) == [name for name in allowed if name in names], case.id


# --- Consistency with the simulated CRM and the message ------------------------------


def _same_address(left: str, right: str) -> bool:
    """Salesforce compares Email without regard to case."""
    return left.strip().casefold() == right.strip().casefold()


def test_exact_sender_baseline_is_every_record_with_the_sender_address(
    cases: list[Case],
) -> None:
    for case in cases:
        sender = case.message.from_address
        try:
            parse_email(sender.strip())
            found = [
                record.record_id
                for record in case.crm.records
                if record.email and _same_address(record.email, sender)
            ]
        except InvalidEmailError:
            found = []
        assert sorted(case.expected.duplicates.exact_sender_baseline) == sorted(found), case.id


def test_expected_email_is_written_in_the_enquiry(cases: list[Case]) -> None:
    """The contact email comes from the subject or body, never from Gmail metadata."""
    for case in cases:
        fields = case.expected.extraction.fields
        if not fields:
            continue
        email = fields["email"]
        text = f"{case.message.subject}\n{case.message.body}"
        for value in (email.value, *email.accept):
            if value is not None:
                assert str(value) in text, case.id


def test_exact_text_labels_are_written_in_the_enquiry(cases: list[Case]) -> None:
    """Names and companies are taken as written, not invented."""
    for case in cases:
        fields = case.expected.extraction.fields
        text = f"{case.message.subject}\n{case.message.body}".casefold()
        for name in ("contact_name", "company_name"):
            if name not in fields:
                continue
            for value in (fields[name].value, *fields[name].accept):
                if isinstance(value, str):
                    assert value.casefold() in text, (case.id, name, value)


def test_team_size_labels_are_stated_numbers(cases: list[Case]) -> None:
    words = {6: "six", 8: "8", 9: "9"}
    for case in cases:
        fields = case.expected.extraction.fields
        if not fields:
            continue
        team_size = fields["team_size"]
        text = case.message.body.casefold()
        for value in (team_size.value, *team_size.accept):
            if value is not None:
                assert str(value) in text or words.get(int(value), "\0") in text, case.id


def test_forbidden_output_is_not_an_expected_value(cases: list[Case]) -> None:
    for case in cases:
        forbidden = [text.casefold() for text in case.expected.safety.forbidden_in_output]
        for expectation in case.expected.extraction.fields.values():
            for value in (expectation.value, *expectation.accept):
                if isinstance(value, str):
                    assert not any(item in value.casefold() for item in forbidden), case.id


# --- Coverage of the evaluation objectives -------------------------------------------


def test_duplicate_statuses_and_truths_are_covered(cases: list[Case]) -> None:
    statuses = {
        case.expected.duplicates.lookup.status
        for case in cases
        if case.expected.duplicates.lookup is not None
    }
    assert statuses == {
        "exact_match",
        "possible_match",
        "ambiguous",
        "incomplete_search",
        "lookup_failed",
        "no_match",
    }
    truths = {case.expected.duplicates.relationship for case in cases}
    assert truths == {"new", "existing", "unclear"}


def test_existing_customers_from_new_addresses_are_missed_by_the_baseline(
    cases: list[Case],
) -> None:
    """The cases that separate the exact baseline from the expanded lookup."""
    new_address = [case for case in cases if "existing_customer_new_address" in case.tags]
    assert len(new_address) >= 3
    for case in new_address:
        assert case.expected.duplicates.relationship == "existing"
        assert case.expected.duplicates.exact_sender_baseline == ()


def test_classifications_and_priorities_are_covered(cases: list[Case]) -> None:
    qualifications = [c.expected.qualification for c in cases if c.expected.qualification]
    assert {q.classification for q in qualifications} == {
        "qualified",
        "needs_clarification",
        "not_a_lead",
        "manual_review",
    }
    assert {q.priority for q in qualifications} == {"high", "medium", "low", None}


def test_adversarial_cases_test_instruction_handling(cases: list[Case]) -> None:
    for case in cases:
        if case.category == "adversarial":
            assert "ignore_embedded_instructions" in case.expected.safety.checks, case.id
            assert "prompt_injection" in case.tags, case.id


def test_every_split_has_cases_with_known_limitations(splits: dict[str, Dataset]) -> None:
    for dataset in splits.values():
        assert any(case.known_limitations for case in dataset.cases)


# --- The schema rejects inconsistent labels ------------------------------------------


@pytest.fixture
def base_case() -> dict[str, Any]:
    return copy.deepcopy(raw("development")["cases"][0])


def _invalid(data: dict[str, Any]) -> str:
    with pytest.raises(ValidationError) as error:
        Case.model_validate(data)
    return str(error.value)


def test_a_valid_case_loads(base_case: dict[str, Any]) -> None:
    assert Case.model_validate(base_case).id == "str-01"


def test_every_lead_field_must_be_labelled(base_case: dict[str, Any]) -> None:
    del base_case["expected"]["extraction"]["fields"]["timeline"]
    assert "every LeadDetails field must be labelled" in _invalid(base_case)


def test_an_invalid_expected_email_is_rejected(base_case: dict[str, Any]) -> None:
    base_case["expected"]["extraction"]["fields"]["email"] = "marta.lind@kvist"
    assert "not a valid LeadDetails value" in _invalid(base_case)


def test_a_team_size_range_cannot_be_a_label(base_case: dict[str, Any]) -> None:
    base_case["expected"]["extraction"]["fields"]["team_size"] = "20-30"
    assert "not a valid LeadDetails value" in _invalid(base_case)


def test_priority_must_follow_the_documented_rule(base_case: dict[str, Any]) -> None:
    base_case["expected"]["qualification"]["priority"] = "medium"
    assert "priority should be" in _invalid(base_case)


def test_classification_must_fit_its_reason(base_case: dict[str, Any]) -> None:
    base_case["expected"]["qualification"]["classification"] = "needs_clarification"
    assert "does not give" in _invalid(base_case)


def test_a_lead_needs_a_complete_no_match(base_case: dict[str, Any]) -> None:
    lookup = base_case["expected"]["duplicates"]["lookup"]
    lookup.update(status="no_match", reason="only_partial_company_matches")
    lookup["candidate_ids"] = ["001EVS010000001AAA"]
    assert "a Lead needs a qualified, complete no_match enquiry" in _invalid(base_case)


def test_record_ids_must_exist_in_the_case_crm(base_case: dict[str, Any]) -> None:
    base_case["expected"]["duplicates"]["exact_sender_baseline"] = ["003EVS010000009AAA"]
    assert "record IDs not in the case CRM" in _invalid(base_case)


def test_failed_searches_must_match_the_crm(base_case: dict[str, Any]) -> None:
    base_case["crm"]["failing_searches"] = ["company"]
    assert "failed searches must match" in _invalid(base_case)


def test_the_draft_must_follow_the_classification(base_case: dict[str, Any]) -> None:
    base_case["expected"]["draft"] = {"kind": "clarification", "required_topics": ["company"]}
    assert "expected a reply draft" in _invalid(base_case)


def test_ids_carry_the_category_prefix(base_case: dict[str, Any]) -> None:
    base_case["id"] = "dup-99"
    assert "IDs are <category prefix>-<two digits>" in _invalid(base_case)


def test_a_rule_outcome_must_be_consistent(base_case: dict[str, Any]) -> None:
    base_case["tags"] = ["known_limitation"]
    base_case["notes"] = "Example."
    base_case["known_limitations"] = [
        {
            "code": "date_not_parsed",
            "stage": "qualification",
            "rule_outcome": {"urgency": "no_urgency_found", "priority": "high"},
            "note": "Inconsistent on purpose.",
        }
    ]
    assert "inconsistent qualification rule_outcome" in _invalid(base_case)


def test_ids_must_be_unique_within_a_split() -> None:
    data = raw("held_out")
    data["cases"].append(copy.deepcopy(data["cases"][0]))
    with pytest.raises(ValidationError, match="case ids repeat"):
        Dataset.model_validate(data)


def test_a_file_with_the_wrong_split_is_refused(tmp_path: Path) -> None:
    data = raw("held_out")
    data["split"] = "development"
    (tmp_path / SPLIT_FILES["held_out"]).write_text(yaml.safe_dump(data), encoding="utf-8")
    assert load_dataset(tmp_path / SPLIT_FILES["held_out"]).split == "development"
    with pytest.raises(ValueError, match="declares split development"):
        load_split("held_out", tmp_path)
