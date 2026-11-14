"""Email address validation shared by extraction, Gmail sender lookup and CRM search.

Only syntax is checked, offline, with email-validator. Internationalized addresses are
valid: Unicode local parts (SMTPUTF8) and internationalized domain names. Whether mail
can be delivered is never checked (that would need DNS lookups), and whether an
integration accepts an international address is decided by that integration.

The original text is never replaced. Derived forms:
- normalized: the local part in Unicode NFC with its case kept, and the domain
  lowercased and IDNA-mapped. Equivalent to the original, never a different mailbox.
- ascii_domain: the domain in IDNA ASCII form (xn--...).
- identity: what two addresses are compared by. The local part is compared exactly
  after NFC, because only the receiving server knows whether its case matters; the
  domain is compared in ASCII form, because domains are case-insensitive.
"""

from dataclasses import dataclass

from email_validator import EmailNotValidError, validate_email

MAX_EMAIL_LENGTH = 254

# Every option is passed explicitly so that email-validator's module-level defaults
# cannot change behaviour.
_OPTIONS = {
    "allow_smtputf8": True,
    "allow_empty_local": False,
    "allow_quoted_local": False,
    "allow_domain_literal": False,
    "allow_display_name": False,
    # strict adds the 64-character limit on the local part.
    "strict": True,
    "check_deliverability": False,
    "test_environment": False,
    "globally_deliverable": True,
}


class InvalidEmailError(ValueError):
    """The value is not a plain email address; the message explains why."""


@dataclass(frozen=True)
class EmailAddress:
    original: str
    local_part: str
    domain: str
    ascii_domain: str

    @property
    def normalized(self) -> str:
        return f"{self.local_part}@{self.domain}"

    @property
    def requires_smtputf8(self) -> bool:
        """True when the local part is not ASCII, so mail needs SMTPUTF8 support."""
        return not self.local_part.isascii()

    @property
    def identity(self) -> str:
        return f"{self.local_part}@{self.ascii_domain}"


def parse_email(value: str) -> EmailAddress:
    """Validate a plain address such as "kari@blåbær.no".

    The value must already be trimmed. Display names, angle brackets, quoted local
    parts, IP-address domains and special-use domains (such as .local) are rejected.
    """
    try:
        checked = validate_email(value, **_OPTIONS)
    except EmailNotValidError as exc:
        raise InvalidEmailError(str(exc)) from None
    return EmailAddress(
        original=value,
        local_part=checked.local_part,
        domain=checked.domain,
        ascii_domain=checked.ascii_domain,
    )


@dataclass(frozen=True)
class EmailDomain:
    original: str
    domain: str
    ascii_domain: str


def parse_domain(value: str) -> EmailDomain:
    """Validate the domain part of an address, such as "blåbær.no" or "xn--blbr-roah.no".

    email-validator has no public domain-only check, so the domain is validated as the
    domain of a minimal address: exactly the rules of parse_email apply, and a domain
    is accepted only if some valid address can use it (at most 252 characters).
    """
    if "@" in value:
        raise InvalidEmailError("A domain cannot contain an @-sign.")
    address = parse_email(f"x@{value}")
    return EmailDomain(original=value, domain=address.domain, ascii_domain=address.ascii_domain)


def is_valid_email(value: str) -> bool:
    try:
        parse_email(value)
    except InvalidEmailError:
        return False
    return True
