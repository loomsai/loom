"""What a server process keeps of a session between its calls: the state of the mentor's
per-call channel. An entry is filed under the org, namespace, caller, user id and session
key of its calls, the caller being the actor of the subject the call acts as (none with
no token), so two subjects that send one user id and session id share no entry, and two
bearers that act for one subject with `X-Loom-On-Behalf-Of` share that subject's. It
holds the hint codes told, how many, and for a bounded number of keys how often each was
set, counted under a keyed digest of the key: no memory key.

The cases call the transports' mentor helpers, `call_hint` and the rule table. No
ClickHouse."""

from __future__ import annotations

import hashlib
import inspect
import re
from collections.abc import Iterator
from contextlib import AbstractContextManager
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.gateway import effective_auth
from server.core import ttl_cache
from server.insights.app import mentor as m
from server.insights.app import mentor_rules
from server.observability import ledger
from server.settings import settings
from tests.unit.principals import acting_as, principal
from tests.unit.test_mentor import _call, _told, _transports

# Longer than a digest, so its text cannot sit in one by chance.
_KEY = "user-b/visa-appointment/lease"
_OTHER = "user-b/passport/renewal-note"
_HERE = {"org": "o", "namespace": "ns", "agent": "a", "user_id": "user-b"}
_STORED = {"memory_id": "1"}
_MISS = {"found": False}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    m.reset_cache()
    monkeypatch.setattr(settings, "mentor_ttl_seconds", 3600, raising=False)
    monkeypatch.setattr(settings, "mentor_max_hints_per_session", 6, raising=False)
    yield
    m.reset_cache()
    # `_told` publishes the code on a context variable that outlives the case.
    ledger.set_hint_context("")


def _entries() -> dict[tuple[str, ...], dict[str, Any]]:
    """Every entry the process holds, by its address."""
    return {address: kept.value for address, kept in m._sessions._items.items()}


def _leaves(value: object) -> Iterator[object]:
    """Every object inside one value of an entry: a dict's keys and values, the members
    of a set or a list, anything else as itself."""
    if isinstance(value, dict):
        for name, held in value.items():
            yield from _leaves(name)
            yield from _leaves(held)
    elif isinstance(value, (set, frozenset, list, tuple)):
        for member in value:
            yield from _leaves(member)
    else:
        yield value


def _set(key: str = _KEY) -> dict[str, str]:
    return {"memory_key": key, "value": "v"}


@_transports
def test_a_sessions_state_holds_hint_codes_counts_and_digests(transport: str) -> None:
    """Twelve sets of one key, a set of another and a get that misses: the entry holds
    the two codes told, their number and a count for each key under an eight-byte digest,
    and neither key as a value, as a dict key or in its `repr`."""
    for _ in range(12):
        _told(transport, "memory.set", {**_HERE, **_set()}, _STORED, "sb")
    _told(transport, "memory.set", {**_HERE, **_set(_OTHER)}, _STORED, "sb")
    _told(transport, "memory.get", {**_HERE, "memory_key": _OTHER}, _MISS, "sb")
    ((address, entry),) = _entries().items()
    for leaf in (leaf for value in entry.values() for leaf in _leaves(value)):
        if isinstance(leaf, str):
            assert leaf in mentor_rules.CALL_HINT_OPS, leaf
        elif isinstance(leaf, bytes):
            assert len(leaf) == 8, leaf
        else:
            assert type(leaf) is int, leaf
    assert _KEY not in repr(entry) and _OTHER not in repr(entry)
    assert address == ("o", "ns", "", "user-b", "sb")
    assert (entry["shown"], entry["count"]) == ({"set_churn", "get_miss"}, 2)
    assert sorted(entry["set_counts"].values()) == [1, 12]


def test_the_fifth_set_of_a_key_is_told_the_same_sentence() -> None:
    told = [_call("memory.set", _set(), _STORED, session="sb", user="user-b") for _ in range(12)]
    assert told[:4] == [None] * 4 and told[5:] == [None] * 7
    assert told[4] == (
        "set_churn",
        "'user-b/visa-appointment/lease' was set 5 times this session: a value that changes "
        "every turn is working_memory.set, not a memory version each time.",
    )


def test_each_key_of_a_session_has_its_own_count() -> None:
    for key in (_KEY, _OTHER):
        assert [_call("memory.set", _set(key), _STORED) for _ in range(4)] == [None] * 4
    churn = _call("memory.set", _set(_OTHER), _STORED)
    assert churn is not None and churn[0] == "set_churn", churn
    assert churn[1].startswith(f"'{_OTHER}' was set 5 times this session: ")
    assert _KEY not in churn[1]


def test_a_keys_digest_is_keyed_by_a_value_of_the_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The digest is eight bytes for any string, a lone surrogate included, and depends
    on the key and on 16 bytes the process drew."""
    digest = mentor_rules._set_key_digest
    first = digest(_KEY)
    assert isinstance(first, bytes) and len(first) == 8
    assert digest(_KEY) == first and digest(_OTHER) != first
    assert first != hashlib.blake2b(_KEY.encode(), digest_size=8).digest()
    assert len(digest("\ud800")) == 8
    salt = mentor_rules._SET_KEY_SALT
    assert isinstance(salt, bytes) and len(salt) == 16
    monkeypatch.setattr(mentor_rules, "_SET_KEY_SALT", bytes(b ^ 0xFF for b in salt))
    assert digest(_KEY) != first


def test_set_churn_is_the_one_per_call_rule_that_reads_a_sessions_state() -> None:
    """Every per-call rule takes the state as `st`, and only `_rule_set_churn` names it
    again. A rule that starts to read or write the state fails here until the calls of the
    first case reach what it keeps."""
    reads = {
        rule.__name__
        for rule in mentor_rules.CALL_RULES
        if len(re.findall(r"\bst\b", inspect.getsource(rule))) > 1
    }
    assert reads == {"_rule_set_churn"}


# --- an entry is its caller's ---------------------------------------------------------

_ALICE, _BOB = "alice-bot", "bob-bot"


def _as(subject: str) -> AbstractContextManager[Any]:
    """A request of the token subject `subject`, which reads the whole namespace."""
    return acting_as(principal(subject=subject, org="o", namespaces=("ns",)))


def _address(subject: str, session: str = "sb") -> tuple[str, ...]:
    return ("o", "ns", f"process:{subject}", "user-b", session)


@_transports
def test_two_token_subjects_that_send_one_user_id_and_session_id_share_no_entry(
    transport: str,
) -> None:
    """Each has its own count of a key's sets and its own codes told: the other's four
    sets do not make a first set the fifth, and a code told to one is still told to the
    other."""

    def told(subject: str, op: str, more: dict[str, str], result: dict[str, Any]) -> str | None:
        with _as(subject):
            hint = _told(transport, op, {**_HERE, **more}, result, "sb")
        return hint[0] if hint else None

    assert [told(_ALICE, "memory.set", _set(), _STORED) for _ in range(4)] == [None] * 4
    assert told(_BOB, "memory.set", _set(), _STORED) is None
    assert told(_ALICE, "memory.set", _set(), _STORED) == "set_churn"
    misses = [told(who, "memory.get", {"memory_key": _OTHER}, _MISS) for who in (_BOB, _ALICE)]
    assert misses == ["get_miss", "get_miss"]
    digest = mentor_rules._set_key_digest(_KEY)
    assert _entries() == {
        _address(_ALICE): {
            "shown": {"set_churn", "get_miss"},
            "count": 2,
            "set_counts": {digest: 5},
        },
        _address(_BOB): {"shown": {"get_miss"}, "count": 1, "set_counts": {digest: 1}},
    }


def test_one_token_subject_keeps_its_count_across_its_calls() -> None:
    """Each call binds the token again: the fifth set of a key finds the four before it."""
    told = []
    for _ in range(5):
        with _as(_ALICE):
            told.append(_call("memory.set", _set(), _STORED, session="sb", user="user-b"))
    assert told[:4] == [None] * 4 and told[4] is not None and told[4][0] == "set_churn"
    assert list(_entries()) == [_address(_ALICE)]


def test_the_session_cap_counts_the_hints_of_each_token_subject_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "mentor_max_hints_per_session", 1, raising=False)
    duplicate = {"memory_id": "1", "duplicate_of": "2"}
    for subject in (_ALICE, _BOB):
        with _as(subject):
            miss = _call("memory.get", {"memory_key": _KEY}, _MISS, session="sb", user="user-b")
            more = _call("memory.set", _set(), duplicate, session="sb", user="user-b")
        assert miss is not None and miss[0] == "get_miss" and more is None, subject
    assert {address: entry["count"] for address, entry in _entries().items()} == {
        _address(_ALICE): 1,
        _address(_BOB): 1,
    }


def test_an_entry_ends_six_hours_after_its_own_first_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two subjects whose sessions start three hours apart: each entry is kept for the six
    hours after its own first call, so the first is new again while the second still
    holds the code it was told."""
    clock = [1000.0]
    monkeypatch.setattr(ttl_cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def miss(subject: str) -> str | None:
        with _as(subject):
            hint = _call("memory.get", {"memory_key": _KEY}, _MISS, session="sb", user="user-b")
        return hint[0] if hint else None

    assert miss(_ALICE) == "get_miss"
    clock[0] += 3 * 3600
    assert (miss(_ALICE), miss(_BOB)) == (None, "get_miss")
    clock[0] += 3 * 3600 + 1
    assert (miss(_ALICE), miss(_BOB)) == ("get_miss", None)


# --- a call sent for another subject is filed under the subject it acts for -----------

_GATEWAY, _OTHER_GATEWAY = "chat-gateway", "support-gateway"


@pytest.fixture
def _trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both gateways may send `X-Loom-On-Behalf-Of`."""
    monkeypatch.setattr(settings, "trusted_callers", f"{_GATEWAY},{_OTHER_GATEWAY}", raising=False)


def _set_for(bearer: str, subject: str) -> str | None:
    """The code a set of the key is told when `bearer` sends it for `subject`: the
    request runs as that subject, as the transport binds it for the header."""
    sent = principal(subject=bearer, org="o", namespaces=("ns",))
    acted = effective_auth(sent, subject)
    assert (acted.subject, acted.impersonated_by) == (subject, bearer)
    with acting_as(acted):
        hint = _call("memory.set", _set(), _STORED, session="sb", user="user-b")
    return hint[0] if hint else None


@pytest.mark.usefixtures("_trusted")
def test_two_bearers_that_act_for_one_subject_share_its_entry() -> None:
    """The entry is the subject's: four sets one bearer sent for it make the set the
    other sends for it the fifth."""
    assert [_set_for(_GATEWAY, _ALICE) for _ in range(4)] == [None] * 4
    assert _set_for(_OTHER_GATEWAY, _ALICE) == "set_churn"
    assert _entries() == {
        _address(_ALICE): {
            "shown": {"set_churn"},
            "count": 1,
            "set_counts": {mentor_rules._set_key_digest(_KEY): 5},
        }
    }


@pytest.mark.usefixtures("_trusted")
def test_one_bearer_that_acts_for_two_subjects_holds_an_entry_for_each() -> None:
    """Four sets sent for one subject do not make the first set sent for another the
    fifth."""
    assert [_set_for(_GATEWAY, _ALICE) for _ in range(4)] == [None] * 4
    assert _set_for(_GATEWAY, _BOB) is None
    assert _set_for(_GATEWAY, _ALICE) == "set_churn"
    digest = mentor_rules._set_key_digest(_KEY)
    assert _entries() == {
        _address(_ALICE): {"shown": {"set_churn"}, "count": 1, "set_counts": {digest: 5}},
        _address(_BOB): {"shown": set(), "count": 0, "set_counts": {digest: 1}},
    }
