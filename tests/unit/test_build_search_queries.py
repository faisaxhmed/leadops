import re

import pytest

from leadops.crm.search import SoqlQuery, build_search_queries, parse_search_criteria

SELECTED_FIELDS = {
    "Lead": {"Id", "Company", "Status", "LastActivityDate"},
    "Contact": {"Id", "AccountId", "Account.Name", "LastActivityDate"},
    "Account": {"Id", "Name", "Type", "LastActivityDate"},
}
QUERY_SHAPE = re.compile(
    r"SELECT (?P<fields>[\w., ]+) FROM (?P<sobject>\w+) "
    r"WHERE (?P<field>\w+) (?P<operator>=|LIKE) '' LIMIT 10"
)
SOQL_ESCAPES = {
    "'": "'",
    '"': '"',
    "\\": "\\",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
}


def split_literals(soql: str) -> tuple[str, list[str]]:
    """Return the query with string literals emptied, and each literal's raw content.

    Follows SOQL's rule that a backslash escapes the next character, so an escaped
    quote stays inside the literal.
    """
    outside, literals, index = [], [], 0
    while index < len(soql):
        if soql[index] != "'":
            outside.append(soql[index])
            index += 1
            continue
        end = index + 1
        while soql[end] != "'":
            end += 2 if soql[end] == "\\" else 1
        literals.append(soql[index + 1 : end])
        outside.append("''")
        index = end + 1
    return "".join(outside), literals


def unescape(literal: str) -> str:
    """Value of a literal compared with =, where only SOQL string escapes apply."""
    return re.sub(r"\\(.)", lambda m: SOQL_ESCAPES[m.group(1)], literal)


def like_matches(pattern: str, text: str) -> bool:
    """Whether a SOQL LIKE pattern matches text: % and _ are wildcards unless escaped."""
    regex = []
    for escaped, character in re.findall(r"(\\.)|(.)", pattern, flags=re.DOTALL):
        if escaped:
            regex.append(re.escape(SOQL_ESCAPES.get(escaped[1], escaped[1])))
        elif character == "%":
            regex.append(".*")
        elif character == "_":
            regex.append(".")
        else:
            regex.append(re.escape(character))
    return re.fullmatch("".join(regex), text, flags=re.DOTALL | re.IGNORECASE) is not None


def parsed(query: SoqlQuery) -> tuple[dict[str, str], str]:
    """Check the query's structure and return its parts and its single literal."""
    shape, literals = split_literals(query.soql)
    match = QUERY_SHAPE.fullmatch(shape)
    assert match, query.soql
    assert len(literals) == 1
    return match.groupdict(), literals[0]


def build(**raw: str) -> list[SoqlQuery]:
    return build_search_queries(parse_search_criteria(**raw))


def test_email_is_an_exact_match_on_lead_and_contact() -> None:
    queries = build(email="ingvild@bryggen.no")

    assert [query.sobject for query in queries] == ["Lead", "Contact"]
    for query in queries:
        parts, literal = parsed(query)
        assert parts["sobject"] == query.sobject
        assert (parts["field"], parts["operator"]) == ("Email", "=")
        assert unescape(literal) == "ingvild@bryggen.no"


def test_email_domain_matches_addresses_ending_in_the_domain() -> None:
    queries = build(email_domain="bryggen.no")

    assert [query.sobject for query in queries] == ["Lead", "Contact"]
    for query in queries:
        parts, pattern = parsed(query)
        assert (parts["field"], parts["operator"]) == ("Email", "LIKE")
        assert like_matches(pattern, "ingvild@bryggen.no")
        assert like_matches(pattern, "Lars.Berg@BRYGGEN.NO")
        assert not like_matches(pattern, "ingvild@notbryggen.no")
        assert not like_matches(pattern, "ingvild@bryggen.no.example")


ANY_OF_SHAPE = re.compile(
    r"SELECT (?P<fields>[\w., ]+) FROM (?P<sobject>\w+) "
    r"WHERE \((?P<field>\w+) (?P<operator>=|LIKE) '' OR (?P=field) (?P=operator) ''\) "
    r"LIMIT 10"
)


def parsed_any_of(query: SoqlQuery) -> tuple[dict[str, str], list[str]]:
    """Check a query with two conditions joined by OR, and return its two literals."""
    shape, literals = split_literals(query.soql)
    match = ANY_OF_SHAPE.fullmatch(shape)
    assert match, query.soql
    assert len(literals) == 2
    return match.groupdict(), literals


@pytest.mark.parametrize("domain", ["blåbær.no", "Blåbær.NO", "xn--blbr-roah.no"])
def test_international_domain_matches_unicode_and_ascii_forms(domain: str) -> None:
    queries = build(email_domain=domain)

    assert [query.sobject for query in queries] == ["Lead", "Contact"]
    for query in queries:
        parts, patterns = parsed_any_of(query)
        assert (parts["field"], parts["operator"]) == ("Email", "LIKE")

        def matches(text: str, patterns: list[str] = patterns) -> bool:
            return any(like_matches(pattern, text) for pattern in patterns)

        assert matches("kari@blåbær.no")
        assert matches("Kari@BLÅBÆR.NO")
        assert matches("kari@xn--blbr-roah.no")
        assert not matches("kari@notblåbær.no")
        assert not matches("kari@xn--notblbr-x2ad.no")
        assert not matches("kari@blåbær.no.example")


def test_unicode_and_punycode_domains_give_the_same_queries() -> None:
    assert build(email_domain="Blåbær.NO") == build(email_domain="xn--blbr-roah.no")


def test_international_email_matches_both_domain_forms() -> None:
    queries = build(email="Øystein@Blåbær.no")

    assert [query.sobject for query in queries] == ["Lead", "Contact"]
    for query in queries:
        parts, literals = parsed_any_of(query)
        assert (parts["field"], parts["operator"]) == ("Email", "=")
        assert {unescape(literal) for literal in literals} == {
            "Øystein@blåbær.no",
            "Øystein@xn--blbr-roah.no",
        }


@pytest.mark.parametrize("raw", [{"email": "øystein@bryggen.no"}, {"email_domain": "bryggen.no"}])
def test_ascii_domain_gives_a_single_condition(raw: dict[str, str]) -> None:
    for query in build(**raw):
        assert " OR " not in query.soql
        parsed(query)


def test_company_is_a_contains_match_on_lead_company_and_account_name() -> None:
    queries = build(company="Bryggen")

    targets = [(query.sobject, parsed(query)[0]["field"]) for query in queries]
    assert targets == [("Lead", "Company"), ("Account", "Name")]
    for query in queries:
        parts, pattern = parsed(query)
        assert parts["operator"] == "LIKE"
        assert like_matches(pattern, "Bryggen Consulting")
        assert like_matches(pattern, "Old Bryggen AS")
        assert not like_matches(pattern, "Fjordline Dental")


def test_name_is_a_contains_match_on_lead_and_contact_name() -> None:
    queries = build(name="Larsen")

    targets = [(query.sobject, parsed(query)[0]["field"]) for query in queries]
    assert targets == [("Lead", "Name"), ("Contact", "Name")]
    for query in queries:
        _, pattern = parsed(query)
        assert like_matches(pattern, "Ingvild Larsen")
        assert not like_matches(pattern, "Lars Berg")


@pytest.mark.parametrize(
    ("value", "matching", "not_matching"),
    [
        ("100% Clean", "Test 100% Clean AS", "100X Clean"),
        ("a_b", "Firma a_b", "aXb"),
        ("50%_off", "Shop 50%_off", "50XYoff"),
    ],
)
def test_percent_and_underscore_match_literally(
    value: str, matching: str, not_matching: str
) -> None:
    for query in build(company=value):
        _, pattern = parsed(query)
        assert like_matches(pattern, matching)
        assert not like_matches(pattern, not_matching)


@pytest.mark.parametrize(
    "company",
    ["O'Brien & Sons", "x' OR Name != '", "it\\'s", "x\\' OR Id != \\'", "Co'; DELETE"],
)
def test_apostrophes_cannot_end_the_string_literal(company: str) -> None:
    for query in build(company=company):
        parts, pattern = parsed(query)
        assert parts["field"] in {"Company", "Name"}
        assert like_matches(pattern, f"Firma {company} AS")


def test_apostrophe_in_an_exact_email_stays_inside_the_literal() -> None:
    for query in build(email="o'brien@bryggen.no"):
        _, literal = parsed(query)
        assert unescape(literal) == "o'brien@bryggen.no"


@pytest.mark.parametrize("company", ["C:\\Temp\\Co", "back\\slash", "ends with \\", "\\%", "\\_x"])
def test_backslashes_match_literally(company: str) -> None:
    for query in build(company=company):
        _, pattern = parsed(query)
        assert like_matches(pattern, company)
        assert not like_matches(pattern, company.replace("\\", ""))


def test_multiple_criteria_give_one_query_per_criterion_per_object_in_order() -> None:
    queries = build(
        email="ingvild@bryggen.no",
        email_domain="bryggen.no",
        company="Bryggen",
        name="Ingvild",
    )

    targets = [(query.sobject, parsed(query)[0]["field"]) for query in queries]
    assert targets == [
        ("Lead", "Email"),
        ("Contact", "Email"),
        ("Lead", "Email"),
        ("Contact", "Email"),
        ("Lead", "Company"),
        ("Account", "Name"),
        ("Lead", "Name"),
        ("Contact", "Name"),
    ]


def test_unset_criteria_produce_no_queries() -> None:
    assert [query.sobject for query in build(company="Bryggen")] == ["Lead", "Account"]


@pytest.mark.parametrize(
    "raw",
    [
        {"email": "ingvild@bryggen.no"},
        {"email_domain": "bryggen.no"},
        {"company": "Bryggen"},
        {"name": "Ingvild"},
    ],
)
def test_only_the_allowed_fields_are_selected_and_limit_is_10(raw: dict[str, str]) -> None:
    for query in build(**raw):
        parts, _ = parsed(query)
        assert {field.strip() for field in parts["fields"].split(",")} == SELECTED_FIELDS[
            query.sobject
        ]
        assert query.soql.endswith(" LIMIT 10")
