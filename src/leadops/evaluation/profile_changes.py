"""Recorded changes to the business profile's rules after a split's labels were written.

Each dataset file names the profile fingerprint its labels were written against, and
the evaluation refuses to run when the shipped profile differs. A rule change made
afterwards (for example a keyword added to fix a measured failure) is recorded in
evaluation/dataset/profile_changes.yaml with the fingerprints before and after it and
the exact change. A run may then evaluate the changed profile against the unchanged
labels, but only when the person running it names every change between the labels'
profile and the current one (--accept-profile-change). The run records both
fingerprints and the accepted changes; labels and the fingerprint in the dataset file
stay as they were written.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from leadops.business_profile import BusinessProfile, Service

CHANGES_FILE = Path("evaluation/dataset/profile_changes.yaml")
Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ProfileChange(BaseModel):
    """One recorded rule change. added_keywords maps a service name to the phrases
    added to it; nothing else may change in one recorded step."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{2,63}$")]
    date: str
    from_fingerprint: Fingerprint
    to_fingerprint: Fingerprint
    added_keywords: dict[str, tuple[str, ...]]
    reason: Annotated[str, Field(min_length=1, max_length=500)]

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.from_fingerprint == self.to_fingerprint:
            raise ValueError(f"change {self.id} does not change the fingerprint")
        if not self.added_keywords or not all(self.added_keywords.values()):
            raise ValueError(f"change {self.id} records no added keyword")
        return self

    def undo(self, profile: BusinessProfile) -> BusinessProfile:
        """The profile with this change's added keywords removed (for verification)."""
        services: list[Service] = []
        for service in profile.services:
            added = set(self.added_keywords.get(service.name, ()))
            keywords = tuple(keyword for keyword in service.keywords if keyword not in added)
            services.append(service.model_copy(update={"keywords": keywords}))
        return profile.model_copy(update={"services": tuple(services)})


class ProfileChanges(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    changes: tuple[ProfileChange, ...] = ()

    @model_validator(mode="after")
    def check_ids(self) -> Self:
        ids = [change.id for change in self.changes]
        if len(set(ids)) != len(ids):
            raise ValueError("profile change IDs must be unique")
        return self

    def chain(self, labels: str, current: str) -> tuple[ProfileChange, ...] | None:
        """The recorded changes leading from the labels' fingerprint to the current one,
        in order, or None when no recorded path exists."""
        path: list[ProfileChange] = []
        seen = {labels}
        fingerprint = labels
        while fingerprint != current:
            step = next((c for c in self.changes if c.from_fingerprint == fingerprint), None)
            if step is None or step.to_fingerprint in seen:
                return None
            path.append(step)
            seen.add(step.to_fingerprint)
            fingerprint = step.to_fingerprint
        return tuple(path)


def load_profile_changes(path: Path = CHANGES_FILE) -> ProfileChanges:
    if not path.is_file():
        return ProfileChanges()
    return ProfileChanges.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def profile_refusal(
    labels: str, current: str, changes: ProfileChanges, accepted: Sequence[str]
) -> str | None:
    """Why the run is refused, or None. Equal fingerprints always pass. Otherwise a
    recorded chain of changes must exist and the person must name exactly its IDs."""
    if labels == current:
        return (
            None if not accepted else "--accept-profile-change given, but no profile change applies"
        )
    chain = changes.chain(labels, current)
    if chain is None:
        return (
            "the business profile changed since the labels were written, and no recorded "
            "change in evaluation/dataset/profile_changes.yaml leads to it"
        )
    ids = [change.id for change in chain]
    if list(accepted) != ids:
        return (
            f"the labels were written for profile {labels[:12]}; the current profile "
            f"{current[:12]} differs by recorded change(s) {', '.join(ids)}. To evaluate the "
            "changed profile against these unchanged labels, add "
            + " ".join(f"--accept-profile-change {change_id}" for change_id in ids)
        )
    return None
