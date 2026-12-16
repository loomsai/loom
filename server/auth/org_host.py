"""Org hosts: with LOOM_ORG_HOST_SUFFIX set, a request to `<org>.<suffix>` is a request
of that org (docs/architecture/cells.md, "Org hosts").

The Host header names the org, so it can only narrow what a caller may do, never say who
the caller is: while a request's host org is bound, a token acts in that org alone
(`authz.may_act_in_org`), a token of another org is refused (`jwt.authenticate_token`),
and a password signs in only to that org's accounts (`login`). With a router (LOOM_CELL
set) the cell serves an org host only for an org its registry replica holds; with no
router the label is the org, read from nothing.
"""

from __future__ import annotations

import contextvars
from urllib.parse import urlsplit

from server.core.cell import normalise_host
from server.settings import settings

_host_org: contextvars.ContextVar[str] = contextvars.ContextVar("loom_host_org", default="")


def current() -> str:
    """The org of the request's host; '' off an org host (and outside a request)."""
    return _host_org.get()


def bind(org: str) -> contextvars.Token[str]:
    """Bind the request's host org, for the transport middleware that resolved the Host."""
    return _host_org.set(org)


def unbind(token: contextvars.Token[str]) -> None:
    _host_org.reset(token)


def suffix() -> str:
    """LOOM_ORG_HOST_SUFFIX as `normalise_host` writes it; '' when org hosts are off."""
    return normalise_host(settings.org_host_suffix) if settings.org_host_suffix else ""


def _name(host: str) -> str:
    """`host` without its port: the port is the deployment's, not the org's, and a proxy
    may pass the Host without it."""
    return urlsplit(f"//{normalise_host(host)}").hostname or ""


def _label(host_header: str) -> str | None:
    """The label a Host has under the suffix: None for a host outside it (or org hosts
    off), '' for a label with no org host (a dot, an invalid or a reserved name)."""
    from server.core import org_names

    under = suffix()
    name = _name(host_header)
    if not under or not name.endswith(f".{under}"):
        return None
    label = name.removesuffix(f".{under}")
    return "" if org_names.refusal(label, org_names.reserved()) else label


def org_of(host_header: str) -> str | None:
    """The org a request's Host names: '' for a host outside the suffix, served as before
    (the deployment's own host is one, as `settings_problem` requires), the org for an org
    host this server serves, and None for any other host under the suffix, which is
    answered 421 whatever the reason, so the answer does not say which orgs exist or
    where."""
    from server.core import org_registry

    label = _label(host_header)
    if label is None:
        return ""
    # A label with a dot, an invalid or a reserved name has no org host, as behind a router.
    if not label or (settings.cell and not org_registry.org_host_org(label)):
        return None
    return label


def awaited(host_header: str) -> bool:
    """Whether a Host under the suffix names a valid org this cell does not serve yet: a
    new org serves once the cell's registry replica holds it, within one sync. Any valid
    label answers the same, so it says nothing of which orgs exist."""
    label = _label(host_header)
    return bool(label) and bool(settings.cell) and org_of(host_header) is None


def serves(org: str) -> bool:
    """Whether this server serves `org`'s host."""
    under = suffix()
    return bool(under) and bool(org) and org_of(f"{org}.{under}") == org


def origin(org: str) -> str:
    """`https://<org>.<suffix>`, in the scheme and on the port of LOOM_PUBLIC_BASE_URL."""
    public = settings.public_base_url.strip()
    parts = urlsplit(public if "://" in public else f"//{public}")
    scheme = parts.scheme or "https"
    port = "" if parts.port in (None, {"https": 443, "http": 80}.get(scheme)) else f":{parts.port}"
    return f"{scheme}://{org}.{suffix()}{port}"


def settings_problem() -> str:
    """Why this configuration cannot serve org hosts ('' when it can, or when they are
    off). The Host only narrows, so it needs a token on every transport, and every URL a
    client is handed comes from LOOM_PUBLIC_BASE_URL, which must sit outside the suffix."""
    if not settings.org_host_suffix:
        return ""
    under = suffix()
    if not under or "." not in under or under.startswith("[") or ":" in under:
        return f"LOOM_ORG_HOST_SUFFIX={settings.org_host_suffix!r} is not a DNS name"
    if not settings.auth_actually_required() or settings.mcp_auth_mode == "open":
        return (
            "LOOM_ORG_HOST_SUFFIX needs authentication on every transport "
            "(LOOM_MCP_AUTH_MODE not open)"
        )
    public = _name(settings.public_base_url)
    if not public:
        return "LOOM_ORG_HOST_SUFFIX needs LOOM_PUBLIC_BASE_URL with a valid host"
    for host in (public, _name(settings.oauth_issuer)):
        if host == under or host.endswith(f".{under}"):
            return f"LOOM_ORG_HOST_SUFFIX covers {host}"
    return ""


def require_settings() -> None:
    if problem := settings_problem():
        raise RuntimeError(f"refusing to start: {problem}")
