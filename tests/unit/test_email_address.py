import pytest

from leadops.crm.search import parse_search_criteria
from leadops.email_address import (
    MAX_EMAIL_LENGTH,
    EmailAddress,
    EmailDomain,
    InvalidEmailError,
    is_valid_email,
    parse_domain,
    parse_email,
)

INTERNATIONAL = [
    "øystein@bryggen.no",
    "kari@blåbær.no",
    "åse@ærlig.no",
    "Øystein.Ås@Blåbær.NO",
    "пользователь@пример.рф",
    "用户@例子.广告",
    "अजय@डाटा.भारत",
    "χρήστης@παράδειγμα.ελ",
]
ASCII = [
    "ingvild@bryggen.no",
    "Ingvild.Larsen@Bryggen-Consulting.NO",
    "kari+leads@mail.example.co.uk",
    "a_b%c@bryggen.no",
    "kari@xn--blbr-roah.no",
]
MALFORMED = [
    "",
    "@",
    "ingvild",
    "ingvild@",
    "@bryggen.no",
    "ingvild@@bryggen.no",
    "ingvild@larsen@bryggen.no",
    ".ingvild@bryggen.no",
    "ingvild.@bryggen.no",
    "in..gvild@bryggen.no",
    "ingvild@-bryggen.no",
    "ingvild@bryggen-.no",
    "ingvild@bryggen..no",
    "ingvild@.bryggen.no",
    "ingvild@bryggen.no.",
    "ingvild@bryggen",
    "ingvild@bryggen.123",
    "ingvild@1.2.3.4",
    "ingvild larsen@bryggen.no",
    " ingvild@bryggen.no",
    "ingvild@bryggen.no ",
]
SECURITY = [
    "ingvild@bryggen.no\r\nBcc: x@y.no",
    "ingvild@bryggen.no\nBcc: x@y.no",
    "ingvild\x00@bryggen.no",
    "ingvild​@bryggen.no",
    "ingvild‮@bryggen.no",
    "ingvild＠bryggen.no",
    "Ingvild <ingvild@bryggen.no>",
    "<ingvild@bryggen.no>",
    "mailto:ingvild@bryggen.no",
    '"ingvild larsen"@bryggen.no',
    '"ingvild"@bryggen.no',
    "ingvild@[1.2.3.4]",
    "ingvild@localhost",
    "ingvild@bryggen.local",
    "ingvild@bryggen.test",
    "ingvild@bryggen.invalid",
    "(ingvild@bryggen.no)",
    "ingvild@bryggen.no}",
]


@pytest.mark.parametrize("email", INTERNATIONAL + ASCII)
def test_valid_addresses_are_accepted(email: str) -> None:
    assert is_valid_email(email)
    assert parse_email(email).original == email


@pytest.mark.parametrize("email", MALFORMED + SECURITY)
def test_malformed_and_unsafe_addresses_are_rejected(email: str) -> None:
    assert not is_valid_email(email)
    with pytest.raises(InvalidEmailError) as info:
        parse_email(email)
    assert str(info.value)


def test_invalid_email_error_is_a_value_error() -> None:
    assert issubclass(InvalidEmailError, ValueError)


# Derived forms


def test_ascii_address_forms() -> None:
    address = parse_email("Ingvild.Larsen@Bryggen.NO")

    assert address == EmailAddress(
        original="Ingvild.Larsen@Bryggen.NO",
        local_part="Ingvild.Larsen",
        domain="bryggen.no",
        ascii_domain="bryggen.no",
    )
    assert address.normalized == "Ingvild.Larsen@bryggen.no"
    assert address.identity == "Ingvild.Larsen@bryggen.no"
    assert not address.requires_smtputf8


def test_international_domain_has_an_ascii_form() -> None:
    address = parse_email("kari@Blåbær.no")

    assert address.original == "kari@Blåbær.no"
    assert address.normalized == "kari@blåbær.no"
    assert address.ascii_domain == "xn--blbr-roah.no"
    assert address.identity == "kari@xn--blbr-roah.no"
    assert not address.requires_smtputf8


def test_international_local_part_requires_smtputf8() -> None:
    address = parse_email("øystein@bryggen.no")

    assert address.requires_smtputf8
    assert address.normalized == "øystein@bryggen.no"


def test_local_part_case_is_kept() -> None:
    assert parse_email("ØYSTEIN@bryggen.no").local_part == "ØYSTEIN"


def test_decomposed_characters_normalize_to_composed_form() -> None:
    address = parse_email("åse@blåbær.no")

    assert address.original == "åse@blåbær.no"
    assert address.normalized == "åse@blåbær.no"


def test_compatibility_characters_in_domains_map_to_their_standard_form() -> None:
    address = parse_email("ingvild@Kaffe.no")

    assert address.original == "ingvild@Kaffe.no"
    assert address.domain == "kaffe.no"


def test_lookalike_domain_is_valid_but_exposed_by_its_ascii_form() -> None:
    address = parse_email("ingvild@brуggen.no")

    assert address.ascii_domain.startswith("xn--")
    assert address.identity != parse_email("ingvild@bryggen.no").identity


@pytest.mark.parametrize("email", ["a{b}@bryggen.no", "a|b@bryggen.no", "-from@bryggen.no"])
def test_gmail_operator_characters_are_valid_but_never_quotes(email: str) -> None:
    assert '"' not in parse_email(email).normalized


# Identity


@pytest.mark.parametrize(
    "first, second",
    [
        ("kari@Bryggen.NO", "kari@bryggen.no"),
        ("kari@blåbær.no", "kari@xn--blbr-roah.no"),
        ("kari@BLÅBÆR.no", "kari@blåbær.no"),
        ("åse@bryggen.no", "åse@bryggen.no"),
    ],
)
def test_same_identity(first: str, second: str) -> None:
    assert parse_email(first).identity == parse_email(second).identity


@pytest.mark.parametrize(
    "first, second",
    [
        ("Kari@bryggen.no", "kari@bryggen.no"),
        ("Øystein@bryggen.no", "øystein@bryggen.no"),
        ("kari@bryggen.no", "kari@bryggen.com"),
        ("kari@bryggen.no", "kari@brуggen.no"),
    ],
)
def test_different_identity(first: str, second: str) -> None:
    assert parse_email(first).identity != parse_email(second).identity


# Boundaries

DOMAIN_185 = ".".join(["b" * 61] * 3)


@pytest.mark.parametrize(
    "email, valid",
    [
        ("a" * 64 + "@bryggen.no", True),
        ("a" * 65 + "@bryggen.no", False),
        ("ø" * 64 + "@bryggen.no", True),
        ("kari@" + "a" * 63 + ".no", True),
        ("kari@" + "a" * 64 + ".no", False),
        # 57 characters of ø are 63 characters in ASCII (punycode) form.
        ("kari@" + "ø" * 57 + ".no", True),
        ("kari@" + "ø" * 58 + ".no", False),
        ("a" * 64 + "@" + DOMAIN_185 + ".nor", True),
        ("a" * 64 + "@" + DOMAIN_185 + ".norw", False),
    ],
)
def test_length_boundaries(email: str, valid: bool) -> None:
    assert is_valid_email(email) is valid


def test_total_length_boundary_cases_are_exact() -> None:
    assert len("a" * 64 + "@" + DOMAIN_185 + ".nor") == MAX_EMAIL_LENGTH
    assert len("a" * 64 + "@" + DOMAIN_185 + ".norw") == MAX_EMAIL_LENGTH + 1


# Domains


@pytest.mark.parametrize(
    "value, domain, ascii_domain",
    [
        ("bryggen.no", "bryggen.no", "bryggen.no"),
        ("Bryggen-Consulting.NO", "bryggen-consulting.no", "bryggen-consulting.no"),
        ("blåbær.no", "blåbær.no", "xn--blbr-roah.no"),
        ("Blåbær.NO", "blåbær.no", "xn--blbr-roah.no"),
        ("xn--blbr-roah.no", "blåbær.no", "xn--blbr-roah.no"),
        ("blåbær.no", "blåbær.no", "xn--blbr-roah.no"),
        ("пример.рф", "пример.рф", "xn--e1afmkfd.xn--p1ai"),
        ("例子.广告", "例子.广告", "xn--fsqu00a.xn--4rr70v"),
    ],
)
def test_domain_forms(value: str, domain: str, ascii_domain: str) -> None:
    parsed = parse_domain(value)

    assert parsed == EmailDomain(original=value, domain=domain, ascii_domain=ascii_domain)


def test_domain_matches_the_domain_of_an_address() -> None:
    assert parse_domain("Blåbær.NO").ascii_domain == parse_email("kari@Blåbær.NO").ascii_domain


@pytest.mark.parametrize(
    "value",
    [
        "",
        "@bryggen.no",
        "ingvild@bryggen.no",
        "bryggen",
        "localhost",
        ".bryggen.no",
        "bryggen..no",
        "bryggen.no.",
        "-bryggen.no",
        "bryggen-.no",
        "bryggen_no.no",
        "bryggen.123",
        "1.2.3.4",
        "[1.2.3.4]",
        "bryggen.local",
        "bryggen.test",
        "a b.no",
        "bryggen.no;x",
        "bryggen{}.no",
        "bryggen.no\r\nx",
        "bryggen​.no",
        "%.no",
        " bryggen.no",
    ],
)
def test_malformed_domains_are_rejected(value: str) -> None:
    with pytest.raises(InvalidEmailError):
        parse_domain(value)


@pytest.mark.parametrize(
    "value, valid",
    [
        ("a" * 63 + ".no", True),
        ("a" * 64 + ".no", False),
        ("ø" * 57 + ".no", True),
        ("ø" * 58 + ".no", False),
        (".".join(["b" * 61] * 4) + ".abcd", True),
        (".".join(["b" * 61] * 4) + ".abcde", False),
    ],
)
def test_domain_length_boundaries(value: str, valid: bool) -> None:
    try:
        parse_domain(value)
    except InvalidEmailError:
        assert not valid
    else:
        assert valid


def test_domain_total_length_boundary_cases_are_exact() -> None:
    assert len(".".join(["b" * 61] * 4) + ".abcd") == 252
    assert len(".".join(["b" * 61] * 4) + ".abcde") == 253


# Consistency with CRM search


@pytest.mark.parametrize("email", INTERNATIONAL + ASCII)
def test_crm_search_accepts_the_normalized_form(email: str) -> None:
    assert parse_search_criteria(email=email).email == parse_email(email).normalized


@pytest.mark.parametrize("email", INTERNATIONAL + ASCII)
def test_crm_domain_search_accepts_the_domain_of_every_valid_address(email: str) -> None:
    domain = parse_email(email).domain

    assert parse_search_criteria(email_domain=domain).email_domain == domain
