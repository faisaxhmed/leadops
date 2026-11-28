from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from leadops.business_profile import (
    BusinessProfile,
    BusinessProfileError,
    contains_phrase,
    load_business_profile,
    normalize_text,
)

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = ROOT / "config" / "business_profile.yaml"


def profile_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": "Test Cleaning",
        "service_area": "Testville",
        "reply_tone": "Friendly",
        "services": [
            {"name": "Office cleaning", "keywords": ["janitorial"]},
            {"name": "Window cleaning"},
        ],
        "excluded_services": [{"name": "Pest control", "keywords": ["rodents"]}],
        "urgency": {"max_days": 14, "phrases": ["asap"], "negations": ["no rush"]},
    }
    data.update(overrides)
    return data


def test_shipped_profile_loads() -> None:
    profile = load_business_profile(SHIPPED)

    assert profile.name
    assert [service.name for service in profile.services] == [
        "Office cleaning",
        "Window cleaning",
        "Floor care",
        "Post-construction cleaning",
    ]
    assert profile.urgency.max_days == 14
    assert len(profile.fingerprint) == 64


def test_fingerprint_is_stable_and_changes_with_the_rules() -> None:
    first = BusinessProfile.model_validate(profile_data())
    again = BusinessProfile.model_validate(profile_data())
    changed = BusinessProfile.model_validate(
        profile_data(urgency={"max_days": 7, "phrases": ["asap"], "negations": ["no rush"]})
    )

    assert first.fingerprint == again.fingerprint
    assert first.fingerprint != changed.fingerprint


def test_service_name_is_its_first_phrase() -> None:
    profile = BusinessProfile.model_validate(profile_data())

    assert profile.services[0].phrases == ("office cleaning", "janitorial")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Post-Construction  clean!", "post construction clean"),
        ("OFFICE_cleaning", "office cleaning"),
        ("ｏｆｆｉｃｅ", "office"),  # full-width letters
        ("Straße", "strasse"),
        ("  ", ""),
        ("Kontor" + chr(0xAD) + "vask i Bergen", "kontor vask i bergen"),
    ],
)
def test_normalize_text(text: str, expected: str) -> None:
    assert normalize_text(text) == expected


@pytest.mark.parametrize(
    ("text", "phrase", "expected"),
    [
        ("we need office cleaning weekly", "office cleaning", True),
        ("office cleaning", "office cleaning", True),
        ("officecleaning", "office cleaning", False),
        ("pesticide stock", "pest", False),
        ("pest problem", "pest", True),
        ("window cleaningx", "window cleaning", False),
    ],
)
def test_contains_phrase_matches_whole_words(text: str, phrase: str, expected: bool) -> None:
    assert contains_phrase(text, phrase) is expected


@pytest.mark.parametrize(
    "overrides",
    [
        {"services": []},
        {"services": [{"name": "Office cleaning"}, {"name": "office  CLEANING"}]},
        {"excluded_services": [{"name": "Office cleaning"}]},
        {"excluded_services": [{"name": "Pest control", "keywords": ["janitorial"]}]},
        {"services": [{"name": "Window cleaning", "keywords": ["Window-cleaning"]}]},
        {"services": [{"name": "!!!"}]},
        {"services": [{"name": "Office cleaning", "keywords": [""]}]},
        {"services": [{"name": "Office cleaning", "keywords": ["x" * 101]}]},
        {"services": [{"name": "Office cleaning", "aliases": ["janitorial"]}]},
        {"name": ""},
        {"unknown": "key"},
        {"urgency": {"max_days": 0, "phrases": ["asap"]}},
        {"urgency": {"max_days": 366, "phrases": ["asap"]}},
        {"urgency": {"max_days": "14", "phrases": ["asap"]}},
        {"urgency": {"max_days": 14, "phrases": []}},
        {"urgency": {"max_days": 14, "phrases": ["..."]}},
        {"urgency": {"max_days": 14, "phrases": ["asap"], "negations": ["--"]}},
    ],
)
def test_invalid_profiles_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        BusinessProfile.model_validate(profile_data(**overrides))


def test_missing_file_raises_profile_error(tmp_path: Path) -> None:
    with pytest.raises(BusinessProfileError, match="cannot read"):
        load_business_profile(tmp_path / "missing.yaml")


def test_malformed_yaml_raises_profile_error(tmp_path: Path) -> None:
    path = tmp_path / "profile.yaml"
    path.write_text("services: [unclosed", encoding="utf-8")

    with pytest.raises(BusinessProfileError, match="cannot read"):
        load_business_profile(path)


def test_invalid_profile_file_raises_profile_error_naming_the_file(tmp_path: Path) -> None:
    path = tmp_path / "profile.yaml"
    path.write_text("name: Only a name\n", encoding="utf-8")

    with pytest.raises(BusinessProfileError, match="invalid business profile") as error:
        load_business_profile(path)
    assert str(path) in str(error.value)


def test_drafting_guidance_does_not_change_the_fingerprint() -> None:
    plain = BusinessProfile.model_validate(profile_data())
    guided = BusinessProfile.model_validate(
        profile_data(
            services=[
                {"name": "Office cleaning", "keywords": ["janitorial"], "ask": ["the floor area"]},
                {"name": "Window cleaning"},
            ],
            next_steps={"reply": "Our team will contact you.", "clarification": "Thank you."},
        )
    )

    assert plain.fingerprint == guided.fingerprint


@pytest.mark.parametrize(
    "text",
    [
        "We will call you within 2 days.",
        "Write to sales@example.com.",
        "See https://example.com.",
        "Our team will contact [name].",
    ],
)
def test_next_step_text_holds_words_only(text: str) -> None:
    with pytest.raises(ValidationError, match="words only"):
        BusinessProfile.model_validate(
            profile_data(next_steps={"reply": text, "clarification": "Thank you."})
        )


def test_excluded_services_have_no_offer_questions() -> None:
    with pytest.raises(ValidationError, match="no offer questions"):
        BusinessProfile.model_validate(
            profile_data(excluded_services=[{"name": "Pest control", "ask": ["the pests"]}])
        )


def test_shipped_profile_has_next_steps_and_offer_questions() -> None:
    profile = load_business_profile(SHIPPED)

    assert profile.next_steps is not None
    assert all(service.ask for service in profile.services)
