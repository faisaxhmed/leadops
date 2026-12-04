import traceback

import pytest
from pydantic import ValidationError

from leadops.crm.search import SearchCriteria, SearchValidationError, parse_search_criteria

FREE_MAIL_DOMAINS = ["gmail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com"]


def rejection(**raw: object) -> SearchValidationError:
    with pytest.raises(SearchValidationError) as info:
        parse_search_criteria(**raw)
    assert info.value.problem
    return info.value


def test_email_is_trimmed_and_its_domain_lowercased() -> None:
    criteria = parse_search_criteria(email="  Ingvild@Bryggen.no ")

    assert isinstance(criteria, SearchCriteria)
    assert criteria.email == "Ingvild@bryggen.no"


@pytest.mark.parametrize(
    "email, normalized",
    [
        ("øystein@bryggen.no", "øystein@bryggen.no"),
        ("kari@BLÅBÆR.no", "kari@blåbær.no"),
        ("пользователь@пример.рф", "пользователь@пример.рф"),
    ],
)
def test_international_email_is_accepted(email: str, normalized: str) -> None:
    assert parse_search_criteria(email=email).email == normalized


def test_unset_fields_stay_empty() -> None:
    criteria = parse_search_criteria(email="ingvild@bryggen.no")

    assert criteria.email_domain is None
    assert criteria.company is None
    assert criteria.name is None


def test_several_criteria_can_be_given_together() -> None:
    criteria = parse_search_criteria(email="ingvild@bryggen.no", company="Bryggen Consulting")

    assert criteria.email == "ingvild@bryggen.no"
    assert criteria.company == "Bryggen Consulting"


def test_email_domain_is_lowercased() -> None:
    assert parse_search_criteria(email_domain="Bryggen-Consulting.NO").email_domain == (
        "bryggen-consulting.no"
    )


def test_free_mail_address_is_allowed_as_exact_email() -> None:
    email = "kari-synthetic@gmail.com"

    assert parse_search_criteria(email=email).email == email


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"email": None, "email_domain": None, "company": None, "name": None},
        {"email": "", "email_domain": "", "company": "", "name": ""},
        {"email": "   ", "email_domain": " \t ", "company": "  ", "name": " "},
    ],
)
def test_missing_or_empty_criteria_are_rejected(raw: dict[str, object]) -> None:
    rejection(**raw)


@pytest.mark.parametrize(
    "email",
    [
        "ingvild.bryggen.no",
        "ingvild@larsen@bryggen.no",
        "@bryggen.no",
        "ingvild@localhost",
        "a" * 244 + "@bryggen.no",
        "a" * 65 + "@bryggen.no",
        "in..gvild@bryggen.no",
        "ingvild@bryggen..no",
        "ingvild@-bryggen.no",
        "ingvild@bryggen.local",
    ],
)
def test_invalid_email_is_rejected(email: str) -> None:
    assert rejection(email=email).field == "email"


def test_email_of_254_characters_is_accepted() -> None:
    email = "a" * 64 + "@" + ".".join(["b" * 61] * 3) + ".nor"

    assert len(email) == 254
    assert parse_search_criteria(email=email).email == email


@pytest.mark.parametrize("domain", [*FREE_MAIL_DOMAINS, "Gmail.COM"])
def test_free_mail_domain_is_rejected(domain: str) -> None:
    assert rejection(email_domain=domain).field == "email_domain"


@pytest.mark.parametrize(
    "domain",
    ["googlemail.com", "live.com", "proton.me", "protonmail.com", "gmx.de", "online.no", "PM.ME"],
)
def test_more_public_providers_are_rejected(domain: str) -> None:
    assert rejection(email_domain=domain).field == "email_domain"


def test_every_free_domain_is_lowercase_ascii() -> None:
    from leadops.crm.search import FREE_DOMAINS

    assert all(domain.isascii() and domain == domain.lower() for domain in FREE_DOMAINS)


@pytest.mark.parametrize(
    "domain", ["gmail.co", "notgmail.com", "mail.gmail.com", "nordvik.example"]
)
def test_similar_company_domains_are_allowed(domain: str) -> None:
    assert parse_search_criteria(email_domain=domain).email_domain == domain


@pytest.mark.parametrize(
    "domain, normalized",
    [
        ("blåbær.no", "blåbær.no"),
        ("Blåbær.NO", "blåbær.no"),
        ("xn--blbr-roah.no", "blåbær.no"),
        ("blåbær.no", "blåbær.no"),
        ("ærlig.no", "ærlig.no"),
        ("пример.рф", "пример.рф"),
        ("例子.广告", "例子.广告"),
    ],
)
def test_international_email_domain_is_normalized(domain: str, normalized: str) -> None:
    assert parse_search_criteria(email_domain=domain).email_domain == normalized


@pytest.mark.parametrize(
    "domain",
    [
        "@bryggen.no",
        "ingvild@bryggen.no",
        "localhost",
        "bryggen_no.no",
        "bryggen.no;x",
        "a b.no",
        ".bryggen.no",
        "bryggen..no",
        "bryggen.no.",
        "-bryggen.no",
        "bryggen.123",
        "1.2.3.4",
        "[1.2.3.4]",
        "bryggen.local",
        "blåbær",
        "bryggen​.no",
        "a" * 64 + ".no",
    ],
)
def test_invalid_email_domain_is_rejected(domain: str) -> None:
    assert rejection(email_domain=domain).field == "email_domain"


@pytest.mark.parametrize("field", ["company", "name"])
@pytest.mark.parametrize("value", ["Ab", "A" * 100])
def test_company_and_name_accept_2_to_100_characters(field: str, value: str) -> None:
    assert getattr(parse_search_criteria(**{field: value}), field) == value


@pytest.mark.parametrize("field", ["company", "name"])
@pytest.mark.parametrize("value", ["A", "A" * 101])
def test_company_and_name_outside_2_to_100_characters_are_rejected(field: str, value: str) -> None:
    assert rejection(**{field: value}).field == field


def test_company_with_percent_is_kept_literally() -> None:
    assert parse_search_criteria(company="100% Clean").company == "100% Clean"


def test_quote_injection_text_is_kept_as_a_plain_value() -> None:
    assert parse_search_criteria(company="x' OR Name != '").company == "x' OR Name != '"


def test_non_ascii_letters_are_accepted() -> None:
    criteria = parse_search_criteria(company="Ålesund Rør AS", name="Bjørn Ødegaard")

    assert criteria.company == "Ålesund Rør AS"
    assert criteria.name == "Bjørn Ødegaard"


@pytest.mark.parametrize("control", ["\x00", "\n", "\x1b", "\x7f"])
@pytest.mark.parametrize(
    ("field", "template"),
    [
        ("email", "ingvild{}@bryggen.no"),
        ("email_domain", "bryggen{}.no"),
        ("company", "Bryggen{}Consulting"),
        ("name", "Ingvild{}Larsen"),
    ],
)
def test_control_characters_are_rejected(field: str, template: str, control: str) -> None:
    assert rejection(**{field: template.format(control)}).field == field


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("email", "zq7marker@@bryggen.no"),
        ("email_domain", "zq7marker@bryggen.no"),
        ("company", "zq7marker" + "x" * 100),
        ("name", "zq7marker\x00"),
    ],
)
def test_rejection_does_not_echo_the_input(field: str, value: str) -> None:
    error = rejection(**{field: value})

    rendered = "".join(traceback.format_exception(error))
    assert error.field == field
    assert value not in rendered
    assert "zq7marker" not in rendered
    assert not isinstance(error.__cause__, ValidationError)
    assert "pydantic_core.ValidationError" not in rendered
