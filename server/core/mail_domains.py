"""Mail domains an org verifies (docs/architecture/cells.md, "Platform sign-in"): one
spelling of a domain for the router's stored key, the TXT name an org publishes, an email's
domain and an ID token's `hd` claim, and the public mail domains no org may claim.
"""

from __future__ import annotations

import re
import unicodedata

import idna

from server.settings import settings

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Mail domains many unrelated people share: a fact about those providers, not a tunable.
# LOOM_PLATFORM_PUBLIC_EMAIL_DOMAINS adds more.
PUBLIC = frozenset(
    {
        "126.com",
        "163.com",
        "aol.com",
        "fastmail.com",
        "gmail.com",
        "gmx.com",
        "gmx.de",
        "gmx.net",
        "googlemail.com",
        "hey.com",
        "hotmail.com",
        "icloud.com",
        "live.com",
        "mac.com",
        "mail.com",
        "mail.ru",
        "me.com",
        "msn.com",
        "outlook.com",
        "pm.me",
        "proton.me",
        "protonmail.com",
        "qq.com",
        "tutanota.com",
        "web.de",
        "yahoo.com",
        "yandex.com",
        "yandex.ru",
        "ymail.com",
        "zoho.com",
    }
)


def normalized(value: object) -> str:
    """`value` as a domain: NFKC, trimmed, lowercased, one trailing dot dropped, as its
    IDNA A-label, each label a DNS label and at least two of them. '' for anything else."""
    if not isinstance(value, str):
        return ""
    domain = unicodedata.normalize("NFKC", value).strip().lower()
    domain = domain.removesuffix(".")
    try:
        domain = idna.encode(domain, uts46=True).decode("ascii")
    except idna.IDNAError:
        return ""
    labels = domain.split(".")
    if len(domain) > 253 or len(labels) < 2 or not all(_LABEL.fullmatch(x) for x in labels):
        return ""
    return domain


def of_email(email: str) -> str:
    """The normalized domain of `email`; '' when it has none."""
    local, at, domain = email.rpartition("@")
    return normalized(domain) if local and at else ""


def public(domain: str) -> bool:
    """Whether normalized `domain` is a public mail domain: built in, or listed in
    LOOM_PLATFORM_PUBLIC_EMAIL_DOMAINS."""
    listed = {normalized(d) for d in settings.platform_public_email_domains.split(",")}
    return domain in PUBLIC or domain in listed
