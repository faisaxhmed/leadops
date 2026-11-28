"""Evaluating a changed business profile against labels written for an earlier one."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from leadops.business_profile import load_business_profile
from leadops.evaluation.profile_changes import (
    ProfileChange,
    ProfileChanges,
    load_profile_changes,
    profile_refusal,
)

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = load_business_profile(ROOT / "config" / "business_profile.yaml")
RECORDED = load_profile_changes(ROOT / "evaluation" / "dataset" / "profile_changes.yaml")
A, B, C = "a" * 64, "b" * 64, "c" * 64


def change(change_id: str, before: str, after: str) -> ProfileChange:
    return ProfileChange(
        id=change_id,
        date="2026-11-28",
        from_fingerprint=before,
        to_fingerprint=after,
        added_keywords={"Office cleaning": ("cleaning of offices",)},
        reason="test",
    )


def test_every_recorded_change_reproduces_its_fingerprints() -> None:
    assert RECORDED.changes
    profile = SHIPPED
    for step in reversed(RECORDED.changes):
        assert profile.fingerprint == step.to_fingerprint
        profile = step.undo(profile)
        assert profile.fingerprint == step.from_fingerprint


def test_equal_fingerprints_need_nothing() -> None:
    assert profile_refusal(A, A, ProfileChanges(), []) is None


def test_a_naming_of_a_change_that_does_not_apply_is_refused() -> None:
    assert profile_refusal(A, A, ProfileChanges(), ["x-change"]) is not None


def test_an_unrecorded_change_is_refused() -> None:
    refused = profile_refusal(A, B, ProfileChanges(), [])

    assert refused is not None and "no recorded change" in refused


def test_a_recorded_change_must_be_named_explicitly() -> None:
    changes = ProfileChanges(changes=(change("first-change", A, B),))

    refused = profile_refusal(A, B, changes, [])

    assert refused is not None and "--accept-profile-change first-change" in refused
    assert profile_refusal(A, B, changes, ["first-change"]) is None


def test_every_change_in_a_chain_must_be_named_in_order() -> None:
    changes = ProfileChanges(changes=(change("first-change", A, B), change("second-change", B, C)))

    assert profile_refusal(A, C, changes, ["second-change"]) is not None
    assert profile_refusal(A, C, changes, ["second-change", "first-change"]) is not None
    assert profile_refusal(A, C, changes, ["first-change", "second-change"]) is None


def test_a_change_must_change_the_fingerprint_and_add_something() -> None:
    with pytest.raises(ValidationError):
        change("same-change", A, A)
    with pytest.raises(ValidationError):
        ProfileChange(
            id="empty-change",
            date="2026-11-28",
            from_fingerprint=A,
            to_fingerprint=B,
            added_keywords={},
            reason="test",
        )


def test_the_runner_refuses_by_default_and_records_an_accepted_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from leadops.evaluation import __main__ as runner

    earlier = RECORDED.changes[0].undo(SHIPPED)
    monkeypatch.setattr(runner, "load_business_profile", lambda: SHIPPED)

    class Labels:
        profile_fingerprint = earlier.fingerprint
        cases = ()

    monkeypatch.setattr(runner, "load_split", lambda split: Labels())
    monkeypatch.setattr(runner, "as_evaluation_cases", lambda cases, split: [])

    assert runner.main(["--out", str(tmp_path / "refused")]) == runner.USAGE_ERROR
    assert not (tmp_path / "refused").exists()
