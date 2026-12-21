"""verify_token refuses every token its configured keys did not sign.

Algorithm confusion, a wrong or odd `kid`, tampering, the registered claims
and malformed Loom claims all end in TokenError — never an uncaught PyJWT
error (a 500) and never an AuthInfo built from a claim of the wrong shape.
Two shapes are refused with them: a `sub` the subject rule refuses (empty or
blank, with whitespace around its name, holding a NUL, spelled like a grant
principal, or `-`), and an `ns_roles` that is neither left out nor null and is
not an object with an entry. `mint_token` signs neither.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from server.auth import keyring, revocation
from server.auth.jwt import RevocationUnavailable, TokenError, mint_token, verify_token
from server.core import principals
from server.core.naming import MINT_NAMESPACES_MAX
from server.settings import settings

_SECRET = "s" * 40


def _pem_pair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return private, public


_PRIVATE, _PUBLIC = _pem_pair()


def _key(algorithm: str, secret: str, public_pem: str = "") -> dict[str, keyring.SigningKey]:
    return {"k1": keyring.SigningKey("k1", algorithm, secret, public_pem, datetime.min)}


@pytest.fixture(autouse=True)
def _hs256(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(revocation, "_loaded", True)
    monkeypatch.setattr(keyring, "_view", keyring._View(loaded=True, keys=_key("HS256", _SECRET)))
    monkeypatch.setattr(settings, "jwt_public_keys_json", "")
    monkeypatch.setattr(settings, "jwt_trusted_issuers", "")


def _rs256(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        keyring, "_view", keyring._View(loaded=True, keys=_key("RS256", _PRIVATE, _PUBLIC))
    )


def _claims(**over: Any) -> dict[str, Any]:
    now = int(time.time())
    base = {
        "sub": "alice",
        "org": "acme",
        "namespaces": ["shop"],
        "roles": ["writer"],
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": now,
    }
    return {k: v for k, v in (base | over).items() if v is not None}


def _hs(claims: dict[str, Any], *, key: str = _SECRET, kid: Any = "k1") -> str:
    """HS256 by hand: PyJWT itself refuses a PEM key or a non-string kid, and
    an attacker's encoder does not."""

    def seg(obj: Any) -> str:
        return jwt.utils.base64url_encode(json.dumps(obj).encode()).decode()

    signing_input = f"{seg({'alg': 'HS256', 'typ': 'JWT', 'kid': kid})}.{seg(claims)}"
    sig = hmac.new(key.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{jwt.utils.base64url_encode(sig).decode()}"


def _refused(token: str) -> str:
    with pytest.raises(TokenError) as ei:
        verify_token(token)
    return str(ei.value)


def test_a_well_formed_token_verifies() -> None:
    assert verify_token(_hs(_claims())).namespaces == ("shop",)


def test_alg_none_is_refused() -> None:
    unsigned = jwt.encode(_claims(), None, algorithm="none")
    assert "is not one of" in _refused(unsigned)


def test_an_hs256_token_under_rs256_is_refused_not_a_500(monkeypatch: pytest.MonkeyPatch) -> None:
    _rs256(monkeypatch)
    # Signed with the only public material an attacker has: the public key.
    assert "has no HS256 key" in _refused(_hs(_claims(), key=_PUBLIC))


def test_rs256_is_refused_where_no_public_key_is_configured() -> None:
    token = jwt.encode(_claims(), _PRIVATE, algorithm="RS256", headers={"kid": "k1"})
    assert "has no RS256 key" in _refused(token)


def test_a_gateway_rs256_token_verifies_beside_hs256(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "jwt_public_keys_json", json.dumps({"gw": _PUBLIC}))
    monkeypatch.setattr(settings, "jwt_trusted_issuers", "gateway")
    token = jwt.encode(_claims(iss="gateway"), _PRIVATE, algorithm="RS256", headers={"kid": "gw"})
    assert verify_token(token).subject == "alice"
    assert verify_token(_hs(_claims())).subject == "alice"


def test_rs256_mint_and_verify_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    _rs256(monkeypatch)
    assert verify_token(mint_token("alice", "acme", ["shop"], ["viewer"])).org == "acme"


@pytest.mark.parametrize("kid", ["nope", 7, ["k1"]])
def test_an_unknown_or_odd_kid_is_refused(kid: Any) -> None:
    _refused(_hs(_claims(), kid=kid))


def test_a_wrong_key_or_a_tampered_payload_is_refused() -> None:
    _refused(_hs(_claims(), key="t" * 40))
    head, _body, sig = _hs(_claims()).split(".")
    forged_body = jwt.utils.base64url_encode(json.dumps(_claims(org="*")).encode()).decode()
    _refused(f"{head}.{forged_body}.{sig}")


@pytest.mark.parametrize(
    "claims",
    [
        _claims(iss="elsewhere"),
        _claims(aud="another-service"),
        _claims(exp=int(time.time()) - 3600),
        _claims(iat=int(time.time()) + 3600),
        _claims(nbf=int(time.time()) + 3600),
        _claims(iat=None),
        _claims(sub=None),
        # PyJWT validates a numeric string; Loom read it as "no expiry" and let it
        # delegate a 90-day child from a parent with minutes left
        _claims(exp=str(int(time.time()) + 600)),
        _claims(iat=str(int(time.time()))),
        _claims(exp=True),
        _claims(sub=7),
    ],
    ids=[
        "iss",
        "aud",
        "expired",
        "future-iat",
        "nbf",
        "no-iat",
        "no-sub",
        "exp-str",
        "iat-str",
        "exp-bool",
        "sub-int",
    ],
)
def test_the_registered_claims_are_enforced(claims: dict[str, Any]) -> None:
    _refused(_hs(claims))


@pytest.mark.parametrize(
    "claims",
    [
        _claims(namespaces="shop"),
        _claims(namespaces=["shop", 3]),
        _claims(ns_write="shop"),
        _claims(roles="writer"),
        _claims(roles=["superuser"]),
        _claims(ns_roles=[["shop", "admin"]]),
        _claims(org=["acme"]),
        # read as namespace-wide, unpinned or a service account, each would widen
        _claims(read_scope="OWN_USER"),
        _claims(read_scope=["own_user"]),
        _claims(read_user_id=0),
        _claims(read_user_id=False),
        _claims(sa="false"),
        _claims(iss=["loom"]),
        # a subject that names no one
        _claims(sub=""),
        _claims(sub="  "),
        # a subject with whitespace around its name
        _claims(sub=" alice"),
        _claims(sub="alice "),
        _claims(sub="\talice"),
        _claims(sub="alice\n"),
        # a role map without an entry, in every falsy spelling but null
        _claims(ns_roles={}),
        _claims(ns_roles=[]),
        _claims(ns_roles=""),
        _claims(ns_roles=0),
        _claims(ns_roles=False),
    ],
    ids=[
        "ns-str",
        "ns-int",
        "ns_write-str",
        "roles-str",
        "roles-unknown",
        "ns_roles-list",
        "org-list",
        "read_scope-case",
        "read_scope-list",
        "read_user_id-int",
        "read_user_id-bool",
        "sa-str",
        "iss-list",
        "sub-empty",
        "sub-blank",
        "sub-leading-space",
        "sub-trailing-space",
        "sub-leading-tab",
        "sub-trailing-newline",
        "ns_roles-empty-object",
        "ns_roles-empty-list",
        "ns_roles-empty-str",
        "ns_roles-zero",
        "ns_roles-false",
    ],
)
def test_a_malformed_loom_claim_is_refused(claims: dict[str, Any]) -> None:
    _refused(_hs(claims))


def test_a_refused_subject_and_a_refused_role_map_say_which_claim_is_refused() -> None:
    """Each refusal names its claim, so a signer reads which one to correct."""
    blank = (
        "claim 'sub': a token subject may not be empty or blank, nor start or end with whitespace"
    )
    assert _refused(_hs(_claims(sub=""))) == blank
    assert _refused(_hs(_claims(sub="  "))) == blank
    assert _refused(_hs(_claims(sub=" alice "))) == blank
    nul = "claim 'sub': a token subject may not contain a NUL character"
    assert _refused(_hs(_claims(sub="a\x00b"))) == nul
    no_entry = "claim 'ns_roles' must be an object with at least one entry"
    assert _refused(_hs(_claims(ns_roles={}))) == no_entry
    assert _refused(_hs(_claims(ns_roles=[["shop", "admin"]]))) == no_entry


def test_a_role_map_is_absent_null_or_holds_an_entry() -> None:
    """The refusal stops at the map without an entry: no claim and JSON null are a flat
    token, and a map with an entry is the map, whatever role its entry names."""
    assert not verify_token(_hs(_claims())).has_ns_roles()
    # `_claims` drops a None, so the null claim is added by hand.
    assert not verify_token(_hs({**_claims(), "ns_roles": None})).has_ns_roles()
    mapped = verify_token(_hs(_claims(ns_roles={"shop": "viewer"})))
    assert mapped.has_ns_roles() and mapped.ns_roles == (("shop", "viewer"),)
    # An entry that names no grant role is still a map: it confers nothing.
    odd = verify_token(_hs(_claims(ns_roles={"shop": "org_admin"})))
    assert odd.has_ns_roles() and odd.best_ns_role() is None


def test_a_subject_with_whitespace_inside_its_name_is_signed_and_verified() -> None:
    """The refusal stops at the ends of the name: whitespace inside it and its case are
    signed and verified as given."""
    assert verify_token(_hs(_claims(sub="Alice Smith"))).subject == "Alice Smith"
    minted = mint_token("Alice Smith", "acme", ["shop"], ["viewer"])
    assert verify_token(minted).subject == "Alice Smith"


@pytest.mark.parametrize(
    "subject",
    ["", "  ", " alice", "alice ", "\talice", "alice\n"],
    ids=["empty", "blank", "leading-space", "trailing-space", "leading-tab", "trailing-newline"],
)
def test_mint_signs_no_subject_verification_refuses(subject: str) -> None:
    """`mint_token` signs no subject `verify_token` refuses: empty, blank, or with whitespace
    around its name."""
    with pytest.raises(ValueError, match="nor start or end with whitespace"):
        mint_token(subject, "acme", ["shop"], ["viewer"])


_NO_CALLER = "a token subject may not be '-', which stands for no caller"


def test_a_token_whose_subject_is_the_sentinel_is_refused_and_the_refusal_names_the_claim() -> None:
    """`-` is what a row and the run ledger hold where no caller is known: a token under
    it would be read as no caller, so verification refuses it and names the claim."""
    assert _refused(_hs(_claims(sub="-"))) == f"claim 'sub': {_NO_CALLER}"


def test_a_refused_subject_is_refused_before_the_revocation_list_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when verification reads the revocation list before the subject rule: with the
    list not loaded, a token whose `sub` is `-` is refused for its claim, which no retry
    lifts, and a token under a subject the rule admits is told the list is unavailable."""
    monkeypatch.setattr(revocation, "_loaded", False)
    with pytest.raises(TokenError) as refused:
        verify_token(_hs(_claims(sub="-")))
    assert type(refused.value) is TokenError
    assert str(refused.value) == f"claim 'sub': {_NO_CALLER}"
    with pytest.raises(RevocationUnavailable):
        verify_token(_hs(_claims(sub="alice")))


def test_an_op_posted_with_a_token_whose_subject_is_the_sentinel_answers_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the op endpoint serves a token whose `sub` is `-`, or refuses it with
    another status or code than 401 `AUTH_INVALID` and the claim's reason."""
    from fastapi.testclient import TestClient

    from server.main import app

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    assert settings.auth_actually_required()
    answer = TestClient(app).post(
        "/v1/memory.search",
        json={"org": "acme", "namespace": "shop", "query": "q"},
        headers={"Authorization": f"Bearer {_hs(_claims(sub='-'))}"},
    )
    assert answer.status_code == 401, answer.text
    detail = answer.json()["detail"]
    assert (detail["code"], detail["message"]) == ("AUTH_INVALID", f"claim 'sub': {_NO_CALLER}")


def test_mint_signs_no_sentinel_subject() -> None:
    """Fails when `mint_token` signs `-`, which verification refuses."""
    with pytest.raises(ValueError) as refused:
        mint_token("-", "acme", ["shop"], ["viewer"])
    assert str(refused.value) == f"{_NO_CALLER}: '-'"


@pytest.mark.parametrize(
    ("subject", "refused"),
    [
        ("", True),
        ("  ", True),
        (" alice ", True),
        ("a\x00b", True),
        ("user:u-1", True),
        ("acme/user:u-1", True),
        ("everyone", True),
        ("Unmapped:U1", True),
        ("-", True),
        ("Alice Smith", False),
        ("a-b", False),
        ("--", False),
        ("sa:--c84b56", False),
        ('sa:it\'s a "test"-c84b56', False),
    ],
    ids=[
        "empty",
        "blank",
        "padded",
        "nul",
        "user",
        "end-user-key",
        "everyone",
        "unmapped",
        "sentinel",
        "space-inside",
        "hyphen-inside",
        "two-hyphens",
        "token-named-hyphen",
        "both-quote-marks",
    ],
)
def test_one_rule_reads_a_subject_at_the_mint_and_at_verification(
    subject: str, refused: bool
) -> None:
    """Fails when the mint signs a subject verification refuses, when verification serves
    one the mint refuses, or when either reads a subject another way than the rule: the
    rule answers a reason exactly where both refuse, and each says that reason."""
    if not refused:
        assert verify_token(mint_token(subject, "acme", ["shop"], ["viewer"])).subject == subject
        assert verify_token(_hs(_claims(sub=subject))).subject == subject
        assert principals.subject_refusal(subject) is None
        return
    with pytest.raises(ValueError) as unsigned:
        mint_token(subject, "acme", ["shop"], ["viewer"])
    unverified = _refused(_hs(_claims(sub=subject)))
    reason = principals.subject_refusal(subject)
    assert reason is not None
    assert str(unsigned.value) == f"{reason}: {subject!r}"
    assert unverified == f"claim 'sub': {reason}"


def test_a_claim_past_a_mint_maximum_or_with_an_entry_that_names_no_namespace_verifies() -> None:
    """Fails when verification refuses, cuts or rewrites a signed claim that a mint
    route refuses to sign: more names than a mint takes, more `roles` entries than there
    are grant roles, and entries that name no namespace."""
    named = [f"team-{index:03d}" for index in range(MINT_NAMESPACES_MAX + 1)]
    named += ["", "-", " padded "]
    roles = ["viewer", "writer", "admin", "viewer"]
    verified = verify_token(_hs(_claims(namespaces=named, roles=roles)))
    assert list(verified.namespaces) == named
    assert [role.name.lower() for role in verified.roles] == roles


def test_mint_signs_no_role_map_without_an_entry() -> None:
    """`mint_token` signs no role map `verify_token` refuses; no map (`None`) and a map
    with an entry are signed."""
    with pytest.raises(ValueError, match="ns_roles must hold at least one entry"):
        mint_token("sa:bot", "acme", [], [], ns_roles={})
    flat = verify_token(mint_token("sa:bot", "acme", ["shop"], ["viewer"], ns_roles=None))
    assert not flat.has_ns_roles()
    mapped = verify_token(mint_token("sa:bot", "acme", ["shop"], [], ns_roles={"shop": "viewer"}))
    assert mapped.ns_roles == (("shop", "viewer"),)


@pytest.mark.parametrize("garbage", ["", "abc", "a.b.c", "e30.e30."])
def test_garbage_is_a_token_error(garbage: str) -> None:
    _refused(garbage)


def test_a_numeric_expiry_bounds_what_the_token_delegates() -> None:
    """The verified `exp` (an int or a float) is the parent's expires_at, which
    delegation clips every child to; only an absent `exp` reads as None."""
    exp = int(time.time()) + 600
    assert verify_token(_hs(_claims(exp=exp))).expires_at == exp
    assert verify_token(_hs(_claims(exp=exp + 0.5))).expires_at == exp
    assert verify_token(_hs(_claims())).expires_at is None


def test_a_well_formed_scope_claim_still_verifies() -> None:
    info = verify_token(_hs(_claims(read_scope="own_user", read_user_id="u1", sa=True)))
    assert (info.read_scope, info.read_user_id, info.is_service_account) == ("own_user", "u1", True)
