"""The configured business profile: services, exclusions, urgency rules and the
business's own wording for drafted replies.

The profile is the only source of business-specific meaning. Qualification matches
extracted enquiry text against it with normalize_text, so a phrase in the profile
and a phrase in an enquiry are compared in the same normalized form.

Drafting guidance (the authorised next-step sentences and the per-service questions
worth asking) shapes replies only. It never changes a qualification decision, so the
fingerprint, which names the rules behind a decision, leaves it out.
"""

import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Annotated, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

DEFAULT_PROFILE_PATH = Path("config/business_profile.yaml")
MAX_PROFILE_TEXT_LENGTH = 200
MAX_PHRASE_LENGTH = 100
MAX_SERVICE_QUESTIONS = 3

_NON_WORD = re.compile(r"[\W_]+")

ProfileText = Annotated[str, Field(min_length=1, max_length=MAX_PROFILE_TEXT_LENGTH)]
Phrase = Annotated[str, Field(min_length=1, max_length=MAX_PHRASE_LENGTH)]


class BusinessProfileError(ValueError):
    """The business profile file is missing, not YAML, or fails validation."""


def normalize_text(text: str) -> str:
    """Compatibility-normalize, case-fold and reduce every run of non-word characters
    (punctuation, hyphens, spaces) to one space. "Post-Construction  clean!" becomes
    "post construction clean"."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return _NON_WORD.sub(" ", folded).strip()


def contains_phrase(normalized_text: str, normalized_phrase: str) -> bool:
    """True when the phrase occurs in the text as whole words. Both are normalized."""
    return f" {normalized_phrase} " in f" {normalized_text} "


class Service(BaseModel):
    """A service. Its name is always one of its match phrases. ask lists what the
    business needs to know to prepare an offer for it (drafting guidance only)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: Annotated[str, Field(min_length=1, max_length=MAX_PHRASE_LENGTH)]
    keywords: tuple[Phrase, ...] = ()
    ask: Annotated[tuple[ProfileText, ...], Field(max_length=MAX_SERVICE_QUESTIONS)] = ()

    @model_validator(mode="after")
    def check_phrases(self) -> Self:
        normalized = [normalize_text(phrase) for phrase in (self.name, *self.keywords)]
        if not all(normalized):
            raise ValueError(f"service {self.name!r} has a phrase with no letters or digits")
        if len(set(normalized)) != len(normalized):
            raise ValueError(f"service {self.name!r} repeats a phrase")
        return self

    @property
    def phrases(self) -> tuple[str, ...]:
        """Normalized match phrases: the name first, then the keywords in order."""
        return tuple(normalize_text(phrase) for phrase in (self.name, *self.keywords))


class UrgencyRules(BaseModel):
    """When an extracted timeline counts as explicitly urgent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_days: Annotated[int, Field(ge=1, le=365, strict=True)]
    phrases: Annotated[tuple[Phrase, ...], Field(min_length=1)]
    negations: tuple[Phrase, ...] = ()

    @model_validator(mode="after")
    def check_phrases(self) -> Self:
        for phrase in (*self.phrases, *self.negations):
            if not normalize_text(phrase):
                raise ValueError(f"urgency phrase {phrase!r} has no letters or digits")
        return self


# Text the business authorises word for word. It is added to drafts by code, so it may
# say what happens next, but it must hold no number, date, address, link or placeholder.
_UNSAFE_AUTHORISED = re.compile(r"[0-9@\[\]{}<>]|https?://|\bwww\.", re.IGNORECASE)


class NextSteps(BaseModel):
    """The business's own sentence on what happens next, one per draft kind."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reply: ProfileText
    clarification: ProfileText

    @model_validator(mode="after")
    def check_text(self) -> Self:
        for text in (self.reply, self.clarification):
            if _UNSAFE_AUTHORISED.search(text) or not normalize_text(text):
                raise ValueError(
                    f"next-step text {text!r} must be words only: no digits, dates, "
                    "addresses, links or placeholders"
                )
        return self


class BusinessProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: ProfileText
    service_area: ProfileText
    reply_tone: ProfileText
    services: Annotated[tuple[Service, ...], Field(min_length=1)]
    excluded_services: tuple[Service, ...] = ()
    urgency: UrgencyRules
    next_steps: NextSteps | None = None

    @model_validator(mode="after")
    def check_services(self) -> Self:
        everything = (*self.services, *self.excluded_services)
        names = [normalize_text(service.name) for service in everything]
        if len(set(names)) != len(names):
            raise ValueError("service names must be unique across services and excluded_services")
        owner: dict[str, str] = {}
        for service in everything:
            for phrase in service.phrases:
                if phrase in owner:
                    raise ValueError(
                        f"phrase {phrase!r} belongs to both {owner[phrase]!r} and {service.name!r}"
                    )
                owner[phrase] = service.name
        if any(service.ask for service in self.excluded_services):
            raise ValueError("excluded services have no offer questions")
        return self

    @property
    def fingerprint(self) -> str:
        """SHA-256 of the validated qualification rules, so a decision can name the rules
        it used. Drafting guidance (next_steps, service ask) is left out: it never
        changes a decision."""
        rules = self.model_dump(
            mode="json",
            exclude={
                "next_steps": True,
                "services": {"__all__": {"ask"}},
                "excluded_services": {"__all__": {"ask"}},
            },
        )
        canonical = json.dumps(rules, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_business_profile(path: Path = DEFAULT_PROFILE_PATH) -> BusinessProfile:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise BusinessProfileError(f"cannot read business profile {path}: {exc}") from None
    try:
        return BusinessProfile.model_validate(data)
    except ValidationError as exc:
        raise BusinessProfileError(f"invalid business profile {path}:\n{exc}") from None
