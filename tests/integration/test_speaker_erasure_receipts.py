"""A person erasure takes the read receipts and ledger rows that name a person with no
Loom account, only in the namespaces its preview searched, and keeps every row that names
a Loom principal.

F has no account: an email and a chat member id. In namespaces A, B and a restricted R,
each holding a meeting F is not in, sit F's rows: a trusted caller acting as itself read
for F as `unmapped:<member id>` (its receipt in both tables and its ledger row), a bot's
digest reached F by email in the audience, a bot's read named F's email as its end user
(its receipts and its ledger row), and the trusted caller acted for F's email
(the receipt, which names F only as its subject, the request's ledger row and a
deferred consistency verdict, which records no impersonation). In A and B the server
writes the acting-for receipt and ledger row from a real `X-Loom-On-Behalf-Of` read; R
refuses that read to a person with no grant there, so R's are written in the same shape.
A's live mirror and a mirror of A written `deleted` hold F's private receipts and ledger
rows. A Loom user's read for F's email stays wherever it is. A's admin erases F in A: B
and R keep theirs. The org admin, with no grant on R, erases F under `["*"]`: B's go and
R's stay. R's admin then erases F in R.

E is a Loom user with a verified email; P1 to P4 are Loom principals whose emails the
erasure of a person G with no account also names: a password account whose handle is its
email, an auto-registered owner row with no contact email, an email only a grant names,
and a user token with no grant and no account whose own reads, served here, are the only
record of it. The erasures of E and of G keep every row naming E or P1 to P4, the receipts
of reads acted for each included, and G's own rows go. Each saga's census ends at zero.

Skips without LOOM_BASE_URL and LOOM_CH_HOST, and when the server under test does not
trust `gateway` (LOOM_TRUSTED_CALLERS), as CI's and the development server do.
"""

from __future__ import annotations

import concurrent.futures
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from loom.erasure import speaker_request_from_preview

from server.core.naming import new_mirror_name
from server.knowledge.domain.discussion import Participant
from server.knowledge.store import mirrors
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

pytestmark = pytest.mark.slow

F_EMAIL = "fay.lind@acme.test"
F_MEMBER = "U0FAYLIND1"
UNMAPPED = f"unmapped:{F_MEMBER}"
TRUSTED = "gateway"  # a trusted caller: a deployment integration, no Loom user
LOOM_USER = "kim@acme.test"
BEN = Participant("Ben Ode", "ben@acme.test", "zoom-ben")
TABLES = ("loom.read_receipts", "loom.read_receipts_private")
EVENTS, PRIVATE_EVENTS = "loom.agent_events", "loom.agent_events_private"
ERASED = "<erased>"
_RECEIPT = ["org", "namespace", "kind", "item_key", "ts", "operation", "actor", "person"]
_RECEIPT += ["audience", "user_id"]
_EVENT = ["org", "namespace", "agent", "user_id", "session_id", "operation", "request_id"]
_EVENT += ["latency_ms", "success", "subject", "impersonated_by", "kind"]
_ACCOUNT = ["org", "namespace", "owner_email", "contact_email", "password_hash"]
_ACCOUNT += ["classification", "created_at", "updated_at"]
_GRANT = ["org", "namespace", "subject", "role", "status", "granted_at", "granted_by"]
_GRANT += ["version"]

# key -> (actor, person, audience, user_id) of a receipt each of A, B and R holds in both
# stores; the unmapped person's as the server writes it for a call that names no user
RECEIPTS = {
    "unmapped": (TRUSTED, UNMAPPED, [], UNMAPPED),
    "audience": ("sa:digest", "", [f"user:{F_EMAIL}"], "-"),
    # a bot's read whose body names F as its end user
    "end-user": ("sa:digest", "", [], F_EMAIL),
    "kept-user": (LOOM_USER, F_EMAIL, [], "-"),
}
# The receipt of the trusted caller's read acting for F, in the ordinary store, as the
# server writes it: F is its subject, and it names no person and no audience.
ACTING_FOR = "acting-for"
ACTED_FOR_RECEIPT = (F_EMAIL, "", [], "-")
# key -> (user_id, subject, impersonated_by, kind) of a ledger row each of them holds
LEDGER = {
    "unmapped": (UNMAPPED, TRUSTED, "", "request"),
    "acting-for": ("-", F_EMAIL, TRUSTED, "request"),
    "verdict": ("-", F_EMAIL, "", "verdict"),
    "end-user": (F_EMAIL, "sa:digest", "", "request"),
    "kept-user": (F_EMAIL, LOOM_USER, "", "request"),
}
# key -> the (user_id, subject) a person erasure of F leaves on that row
LEDGER_AFTER = {
    "unmapped": (ERASED, TRUSTED),
    "acting-for": ("-", ERASED),
    "verdict": ("-", ERASED),
    "end-user": (ERASED, "sa:digest"),
    "kept-user": (F_EMAIL, LOOM_USER),
}


def _post(url: str, token: str, op: str, body: dict[str, Any], **headers: str) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}", **headers},
        timeout=90,
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _trusted(url: str, token: str) -> None:
    """Skip unless the server trusts the token's subject to act for someone."""
    r = httpx.get(
        f"{url}/v1/whoami",
        headers={"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": F_EMAIL},
        timeout=30,
    )
    assert r.status_code == 200, r.text[:500]
    if r.json()["impersonated_by"] != TRUSTED:
        pytest.skip(f"the server under test does not trust {TRUSTED!r} (LOOM_TRUSTED_CALLERS)")


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def _directory(ch: Any, accounts: Sequence[list[Any]], grants: Sequence[list[Any]]) -> None:
    """Directory rows (org, namespace, handle, contact email, password hash,
    classification) and grants (org, namespace, subject, role)."""
    now = _now()
    if accounts:
        ch.insert("loom.namespaces", [[*a, now, now] for a in accounts], column_names=_ACCOUNT)
    if grants:
        rows = [[*g, "active", now, "ops", time.time_ns()] for g in grants]
        ch.insert("loom.namespace_grants", rows, column_names=_GRANT)


def _receipts(
    ch: Any, org: str, ns: str, rows: dict[str, tuple[Any, ...]], tables: Sequence[str] = TABLES
) -> None:
    at = _now() - timedelta(minutes=1)
    for table in tables:
        ch.insert(
            table,
            [[org, ns, "memory", key, at, "memory.get", *cols] for key, cols in rows.items()],
            column_names=_RECEIPT,
        )


def _ledger(
    ch: Any, org: str, ns: str, rows: dict[str, tuple[str, ...]], table: str = EVENTS
) -> None:
    """Ledger rows whose request id is `<ns>.<key>`."""
    ch.insert(
        table,
        [
            [org, ns, "w", user_id, "-", "memory.ask.consistency" if kind == "verdict"
             else "memory.get", f"{ns}.{key}", 3, True, subject, by, kind]
            for key, (user_id, subject, by, kind) in rows.items()
        ],
        column_names=_EVENT,
    )  # fmt: skip


def _keys(ch: Any, table: str, org: str, ns: str) -> list[str]:
    rows = ch.query(
        f"SELECT item_key FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " ORDER BY item_key",
        parameters={"org": org, "ns": ns},
    ).result_rows
    return [str(r[0]) for r in rows]


def _names(ch: Any, org: str, ns: str, table: str = EVENTS) -> dict[str, tuple[str, str]]:
    """The ledger rows of `ns` under a request id `<ns>.<key>`: key -> (user_id, subject)."""
    rows = ch.query(
        f"SELECT request_id, user_id, subject FROM {table} WHERE org = {{org:String}}"
        " AND namespace = {ns:String} AND startsWith(request_id, {prefix:String})",
        parameters={"org": org, "ns": ns, "prefix": f"{ns}."},
    ).result_rows
    return {str(rid).removeprefix(f"{ns}."): (str(u), str(s)) for rid, u, s in rows}


def _read(url: str, token: str, scope: dict[str, str], uri: str) -> None:
    """A search that finds the memory and a read of the document, each retried until
    the item is there to read."""
    search = {**scope, "query": "fact"}
    wait_until(
        lambda: _post(url, token, "memory.search", search)["results"],
        max_wait=30,
        description="a search that finds the memory",
    )
    wait_until(
        lambda: _post(url, token, "knowledge.get", {**scope, "source_uri": uri})["found"],
        max_wait=30,
        description="a read of the document",
    )


def _erase(
    url: str, token: str, org: str, namespaces: list[str], identifiers: dict[str, list[str]]
) -> list[str]:
    """Preview and confirm a person erasure and wait for it to complete with no residue;
    the namespaces its preview searched."""
    request = {"org": org, "namespaces": namespaces, "identifiers": identifiers}
    answer = _post(url, token, "erasure.speaker_preview", request)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-9"
    )
    started = _post(url, token, "erasure.request", {"org": org, **body})
    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(
            _post(url, token, "erasure.status", {"org": org, "erasure_id": started["erasure_id"]})
        )
        return status.get("status") in ("completed", "failed", "abandoned")

    wait_until(done, max_wait=420, interval=2, description="the person erasure's end")
    assert (status["status"], status["residue_count"]) == ("completed", 0), status
    return sorted(block["namespace"] for block in answer["namespaces"])


def _acted_for_read(url: str, token: str, ch: Any, org: str, ns: str) -> None:
    """The trusted caller reads a memory of `ns` acting for F, under the request id
    `<ns>.acting-for`, once the receipt and the ledger row of the read have landed."""
    scope = {"org": org, "namespace": ns, "agent": "w", "memory_key": ACTING_FOR}
    _post(url, token, "memory.set", {**scope, "value": "a fact"})
    got = _post(
        url,
        token,
        "memory.get",
        scope,
        **{"X-Loom-On-Behalf-Of": F_EMAIL, "X-Request-Id": f"{ns}.{ACTING_FOR}"},
    )
    assert got["found"], got
    wait_until(
        lambda: ACTING_FOR in _keys(ch, TABLES[0], org, ns) and ACTING_FOR in _names(ch, org, ns),
        max_wait=30,
        description="the acting-for read's receipt and ledger row",
    )


class _World:
    """F's rows in A, B, R and A's two mirrors, and what each erasure leaves of them."""

    def __init__(self, ch: Any, url: str, mint: Callable[..., str]) -> None:
        self.ch, self.org = ch, unique_org("speaker-receipts")
        tag = uuid.uuid4().hex[:6]
        self.a, self.b, self.r = f"sr-a-{tag}", f"sr-b-{tag}", f"sr-r-{tag}"
        self.live, self.gone = new_mirror_name(), new_mirror_name()
        gateway = mint(org=self.org, namespaces=[self.a, self.b], subject=TRUSTED)
        _trusted(url, gateway)
        # Classified before the server first reads the org's restricted set; R's admin
        # holds the direct grant a restricted namespace asks of its token's subject.
        _directory(
            ch,
            [[self.org, self.r, "ops", "", "", "restricted"]],
            [[self.org, self.r, "rhea", "admin"]],
        )

        async def seed() -> None:
            # A meeting F is not in makes each one a namespace `["*"]` searches.
            for ns in (self.a, self.b, self.r):
                src = _speakers.source(self.org, ns, "Weekly planning", "recording")
                await sources_store.insert_source(src)
                await _speakers.meeting(src, "Weekly planning", [("Ben Ode", "Ship it.")], [BEN])
            await mirrors.add_mirror(self.org, self.a, self.live)
            await mirrors.add_mirror(self.org, self.a, self.gone)
            await mirrors.forget_mirrors(self.org, {self.gone: self.a})

        run(seed)
        by_hand = {k: v for k, v in LEDGER.items() if k != ACTING_FOR}
        for ns in (self.a, self.b, self.r):
            _receipts(ch, self.org, ns, RECEIPTS)
            if ns == self.r:
                # R refuses the read to a person with no grant there: its rows are written
                # as the server writes A's and B's.
                _receipts(ch, self.org, ns, {ACTING_FOR: ACTED_FOR_RECEIPT}, TABLES[:1])
                _ledger(ch, self.org, ns, LEDGER)
            else:
                _acted_for_read(url, gateway, ch, self.org, ns)
                _ledger(ch, self.org, ns, by_hand)
        for mirror in (self.live, self.gone):
            _receipts(ch, self.org, mirror, {"mirror": RECEIPTS["unmapped"]}, TABLES[1:])
            _ledger(ch, self.org, mirror, {"mirror": LEDGER["unmapped"]}, PRIVATE_EVENTS)

    def check(self, erased: set[str]) -> None:
        """F's rows are gone from the namespaces in `erased`, and from A's mirrors with A,
        and whole everywhere else; the Loom user's read for F stays everywhere."""
        for ns in (self.a, self.b, self.r):
            for table in TABLES:
                held = [*RECEIPTS, ACTING_FOR] if table == TABLES[0] else RECEIPTS
                keys = ["kept-user"] if ns in erased else sorted(held)
                assert _keys(self.ch, table, self.org, ns) == keys, (table, ns)
            ledger = LEDGER_AFTER if ns in erased else {k: v[:2] for k, v in LEDGER.items()}
            assert _names(self.ch, self.org, ns) == ledger, ns
        took = self.a in erased
        for mirror in (self.live, self.gone):
            assert _keys(self.ch, TABLES[1], self.org, mirror) == ([] if took else ["mirror"])
            ledger = {"mirror": LEDGER_AFTER["unmapped"] if took else LEDGER["unmapped"][:2]}
            assert _names(self.ch, self.org, mirror, PRIVATE_EVENTS) == ledger, mirror


def test_a_person_erasure_takes_a_non_users_rows_only_where_its_preview_searched(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    world = _World(ch_client, control_plane_url, mint_test_token)
    org, a, b, r = world.org, world.a, world.b, world.r
    f = {"emails": [F_EMAIL], "slack_user_ids": [F_MEMBER]}
    world.check(set())

    a_admin = mint_test_token(org=org, namespaces=[a], roles=["admin"], subject="ada")
    assert _erase(control_plane_url, a_admin, org, [a], f) == [a]
    world.check({a})

    # No grant on R: the org-wide preview leaves R out, and so does the erasure.
    org_admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    assert _erase(control_plane_url, org_admin, org, ["*"], f) == sorted([a, b])
    world.check({a, b})

    r_admin = mint_test_token(org=org, namespaces=[r], roles=["admin"], subject="rhea")
    assert _erase(control_plane_url, r_admin, org, [r], f) == [r]
    world.check({a, b, r})


E_EMAIL = "eve.marsh@acme.test"
E_MEMBER = "U0EVEMARSH"
G_EMAIL = "gil.ortega@acme.test"
P1, P2, P3, P4 = (f"p{i}.lane@acme.test" for i in range(1, 5))
PRINCIPALS = (E_EMAIL, P1, P2, P3, P4)


def test_a_person_erasure_keeps_every_row_that_names_a_loom_principal(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, h = unique_org("speaker-principals"), f"sp-h-{uuid.uuid4().hex[:6]}"
    _directory(
        ch_client,
        [
            # E: an account whose contact email single sign-on verified.
            [org, "eve", "eve", E_EMAIL, "", "standard"],
            # P1: a password account whose handle is its email, linked by nobody.
            [org, "p1-home", P1, "", "argon2-hash", "standard"],
            # P2: the row auto-registration writes for a first write under the email.
            [org, "p2-notes", P2, "", "", "standard"],
        ],
        # P3: only a grant names the email.
        [[org, h, P3, "viewer"]],
    )
    admin = mint_test_token(org=org, namespaces=[h], roles=["admin"], subject="ada")
    scope = {"org": org, "namespace": h, "agent": "w"}
    uri = f"doc://runbooks/vault-{uuid.uuid4().hex[:6]}"
    _post(control_plane_url, admin, "memory.set", {**scope, "memory_key": "k", "value": "a fact"})
    _post(
        control_plane_url, admin, "knowledge.add", {**scope, "content": "a page", "source_uri": uri}
    )

    # P3 reads under its grant, and P4 with a user token alone: the server writes the
    # receipts and the ledger request rows that name each.
    for p in (P3, P4):
        token = mint_test_token(
            org=org, namespaces=[h], roles=["viewer"], subject=p, is_service_account=False
        )
        _read(control_plane_url, token, scope, uri)

    def readers() -> tuple[int, int]:
        """(receipts, own request rows of the ledger) the readers' reads left."""
        rows = ch_client.query(
            "SELECT (SELECT count() FROM loom.read_receipts WHERE org = {org:String}"
            " AND namespace = {ns:String} AND actor IN {p:Array(String)}"
            " AND operation IN ('memory.search', 'knowledge.get')),"
            " (SELECT count() FROM loom.agent_events WHERE org = {org:String}"
            " AND kind = 'request' AND impersonated_by = '' AND subject IN {p:Array(String)})",
            parameters={"org": org, "ns": h, "p": [P3, P4]},
        ).result_rows
        return int(rows[0][0]), int(rows[0][1])

    def each_landed() -> tuple[int, int] | None:
        n = readers()
        return n if min(n) >= 4 else None

    landed = wait_until(
        each_landed, max_wait=60, interval=1, description="the readers' receipts and rows"
    )
    read_keys = _keys(ch_client, TABLES[0], org, h)

    # Each principal in every role a receipt holds, and acted for by the trusted caller,
    # whose receipt names them only as its subject; G, a person with no account, acted for.
    named = {p: (p, p, [f"user:{p}"], p) for p in PRINCIPALS}
    acted = {f"acted:{p}": (p, "", [], "-") for p in PRINCIPALS}
    _receipts(ch_client, org, h, {**named, **acted, "g": (G_EMAIL, "", [], "-")})
    acted_for = {p: ("-", p, TRUSTED, "request") for p in (*PRINCIPALS, G_EMAIL)}
    _ledger(ch_client, org, h, acted_for)

    # Both erasures at once: each takes its own person's rows alone.
    e = {"emails": [E_EMAIL], "slack_user_ids": [E_MEMBER]}
    g = {"emails": [G_EMAIL, P1, P2, P3, P4]}
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        erasures = [pool.submit(_erase, control_plane_url, admin, org, [h], who) for who in (e, g)]
        assert [done.result() for done in erasures] == [[h], [h]]

    assert _keys(ch_client, TABLES[0], org, h) == sorted([*read_keys, *PRINCIPALS, *acted])
    assert _keys(ch_client, TABLES[1], org, h) == sorted([*PRINCIPALS, *acted])
    assert _names(ch_client, org, h) == {
        **{p: ("-", p) for p in PRINCIPALS},
        G_EMAIL: ("-", ERASED),
    }
    assert readers() == landed  # the readers' own rows still name each
