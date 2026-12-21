"""memory.apply end to end: filter target with dry run then
enforce, a locked row as a refused row, label add / remove, demote,
search target, truncation; the marks of pinned, verified and file-rule rows, their
totals, and the three predicates that leave such rows in or out; an enforcing call
raced by another client's writes; and the enforcing call bound to its preview: it names
the rows a preview answered, each at its version, and a row that changed, is gone or
is held by another identity is refused while the rest apply."""

from __future__ import annotations

import asyncio
import time
import uuid

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import past_rate_limit, unique_org

ORG = unique_org("apply")


def _post(client: httpx.Client, op: str, body: dict) -> httpx.Response:
    return client.post(f"/v1/{op}", json=body)


@pytest.fixture
def ns() -> str:
    return f"ap-{uuid.uuid4().hex[:6]}"


@pytest.fixture
def writer(control_plane_url: str, mint_test_token):
    tok = mint_test_token(org=ORG, namespaces=["*"], roles=["writer"], subject="w1")
    with httpx.Client(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {tok}"}, timeout=30.0
    ) as c:
        yield c


def _ident(ns: str, **extra) -> dict:
    return {"org": ORG, "namespace": ns, "agent": "t", **extra}


def _set(c: httpx.Client, ns: str, key: str, value: str, tags: list[str]) -> dict:
    r = _post(
        c,
        "memory.set",
        _ident(ns, memory_key=key, value=value, memory_type="semantic", tags=tags, classify=False),
    )
    assert r.status_code == 200, r.text
    return r.json()


def _rows_of(preview: dict) -> list[dict]:
    """The rows a preview answered as `would_apply`, as `target.rows` takes them."""
    return [
        {"memory_key": row["memory_key"], "version": row["version_text"]}
        for row in preview["rows"]
        if row["status"] == "would_apply"
    ]


def _enforcing(body: dict, rows: list[dict]) -> dict:
    """`body`'s action, block and reason as an enforcing call over `rows`."""
    kept = {k: v for k, v in body.items() if k not in ("limit", "dry_run")}
    return {**kept, "target": {"rows": rows}, "dry_run": False}


def _apply_reviewed(client: httpx.Client, body: dict) -> dict:
    """Preview `body`, then send the rows the preview answered as `would_apply`, each at
    the version it showed: the enforcing call's answer."""
    preview = _post(client, "memory.apply", {**body, "dry_run": True})
    assert preview.status_code == 200, preview.text
    rows = _rows_of(preview.json())
    assert rows, preview.text
    r = _post(client, "memory.apply", _enforcing(body, rows))
    assert r.status_code == 200, r.text
    return r.json()


def test_filter_dry_run_then_enforce_with_a_locked_row(writer: httpx.Client, ns: str) -> None:
    for i in range(4):
        _set(writer, ns, f"mig_{i}", f"q3 migration note {i}", ["q3-migration", "infra"])
    _set(writer, ns, "keep", "unrelated", ["other"])
    r = _post(
        writer, "memory.lock", _ident(ns, memory_key="mig_3", mode="no_delete", reason="audit")
    )
    assert r.status_code == 200 and r.json()["locked"]

    body = _ident(
        ns,
        target={"filter": {"tags_any": ["q3-migration"]}},
        action="delete",
        reason="migration closed",
        limit=10,
    )
    r = _post(writer, "memory.apply", body)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["dry_run"] and d["target"] == "filter" and d["matched"] == 4
    assert d["would_apply"] == 3 and d["refused"] == 1 and d["applied"] == 0 and not d["truncated"]
    refused = [x for x in d["rows"] if x["status"] == "refused"][0]
    assert refused["memory_key"] == "mig_3" and "locked no_delete" in refused["detail"]
    # nothing happened
    assert _post(writer, "memory.get", _ident(ns, memory_key="mig_0")).json()["found"]

    # limit smaller than the match → truncated
    r = _post(writer, "memory.apply", {**body, "limit": 2})
    assert r.status_code == 200 and r.json()["truncated"] is True and r.json()["matched"] == 2

    # An enforcing call by filter is refused: it takes the rows of a preview.
    r = _post(writer, "memory.apply", {**body, "dry_run": False})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "VALIDATION_FAILED", r.text
    assert "preview first" in r.text
    assert _post(writer, "memory.get", _ident(ns, memory_key="mig_0")).json()["found"]

    # The three rows the preview would apply are sent; the locked row is not.
    d = _apply_reviewed(writer, body)
    assert d["target"] == "rows" and d["matched"] == 3
    assert d["applied"] == 3 and d["refused"] == 0
    for i in range(3):
        assert not _post(writer, "memory.get", _ident(ns, memory_key=f"mig_{i}")).json()["found"]
    assert _post(writer, "memory.get", _ident(ns, memory_key="mig_3")).json()["found"]
    assert _post(writer, "memory.get", _ident(ns, memory_key="keep")).json()["found"]


def test_label_demote_expire_and_search_targets(writer: httpx.Client, ns: str) -> None:
    _set(writer, ns, "rb_1", "runbook: rotate the CH password quarterly", ["runbook"])
    _set(writer, ns, "rb_2", "runbook: failover steps for the staging service", ["runbook"])
    _set(writer, ns, "note", "a note about lunch", ["misc"])

    d = _apply_reviewed(
        writer,
        _ident(
            ns,
            target={"keys": ["rb_1", "rb_2", "nope"]},
            action="label",
            reason="tag runbooks",
            label={"tags": ["ops", "runbook"], "mode": "add"},
        ),
    )
    assert d["matched"] == 2 and d["applied"] == 2
    got = _post(writer, "memory.get", _ident(ns, memory_key="rb_1")).json()
    assert sorted(got["tags"]) == ["ops", "runbook"]

    d = _apply_reviewed(
        writer,
        _ident(
            ns,
            target={"keys": ["rb_1"]},
            action="label",
            reason="untag",
            label={"tags": ["ops"], "mode": "remove"},
        ),
    )
    assert d["applied"] == 1
    assert _post(writer, "memory.get", _ident(ns, memory_key="rb_1")).json()["tags"] == ["runbook"]

    d = _apply_reviewed(
        writer,
        _ident(
            ns,
            target={"filter": {"tags_all": ["runbook"]}},
            action="demote",
            reason="aging",
            limit=10,
            demote={"confidence_factor": 0.5},
        ),
    )
    assert d["applied"] == 2
    got = _post(writer, "memory.get", _ident(ns, memory_key="rb_2")).json()
    assert abs(got["confidence"] - 0.5) < 1e-3

    d = _apply_reviewed(
        writer,
        _ident(
            ns,
            target={"keys": ["rb_2"]},
            action="expire",
            reason="review in a day",
            expire={"ttl_seconds": 86400, "on_expire": "demote"},
        ),
    )
    assert d["applied"] == 1
    got = _post(writer, "memory.get", _ident(ns, memory_key="rb_2")).json()
    assert (
        got["expires_at"]
        and got["on_expire"] == "demote"
        and got["expire_reason"] == "review in a day"
    )

    r = _post(
        writer,
        "memory.apply",
        _ident(
            ns,
            target={"search": {"query": "runbook failover password"}},
            action="lock",
            reason="freeze runbooks",
            limit=5,
            lock={"mode": "read_only"},
        ),
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["target"] == "search" and d["matched"] >= 1
    assert all(x["status"] == "would_apply" for x in d["rows"])
    keys = {x["memory_key"] for x in d["rows"]}
    assert "rb_1" in keys or "rb_2" in keys


# ---------------------------------------------------------------- protected rows

_PINNED = ("old_pin_0", "old_pin_1")
_VERIFIED = "old_verified"
_FILES = "old_files"
_PLAIN = tuple(f"old_{i}" for i in range(6))
_PROTECTED = (*_PINNED, _VERIFIED)


def _apply(c: httpx.Client, ns: str, target: dict, **more) -> httpx.Response:
    body = {"action": "delete", "reason": "old notes", "limit": 50, **more}
    return _post(c, "memory.apply", _ident(ns, target=target, **body))


def _text(key: str) -> str:
    # Unlike any other row's text, so no write is judged against a pinned peer.
    return f"{key} {uuid.uuid4().hex} {uuid.uuid4().hex}"


def _seed_old(c: httpx.Client, ns: str) -> None:
    """Ten rows tagged `old`: two pinned, one verified for its current content and one
    with file rules; and one row with another tag."""
    for key in (*_PLAIN, _VERIFIED):
        _set(c, ns, key, _text(key), ["old"])
    _set(c, ns, "other", _text("other"), ["kept"])
    with_files = _ident(
        ns,
        memory_key=_FILES,
        value=_text(_FILES),
        memory_type="semantic",
        tags=["old"],
        classify=False,
        files=["src/app.py"],
    )
    assert _post(c, "memory.set", with_files).status_code == 200
    for key in _PINNED:
        pin = _ident(
            ns,
            memory_key=key,
            value=_text(key),
            memory_type="semantic",
            tags=["old"],
            classify=False,
        )
        r = _post(c, "memory.pin", pin)
        assert r.status_code == 200 and r.json()["pinned"] is True, r.text
    r = _post(c, "memory.verify", _ident(ns, memory_key=_VERIFIED))
    assert r.status_code == 200 and r.json()["changed"] is True, r.text


def _marks(answer: dict) -> dict[str, tuple[bool, bool, bool]]:
    """Each row's three marks by key; a row that lacks one fails here."""
    return {
        row["memory_key"]: (row["pinned"], row["verified"], row["has_files"])
        for row in answer["rows"]
    }


_OLD = {"filter": {"tags_all": ["old"]}}
_OLD_UNPROTECTED = {"filter": {"tags_all": ["old"], "pinned": False, "verified": False}}
_NONE = (False, False, False)
_OLD_MARKS = {
    **dict.fromkeys(_PLAIN, _NONE),
    **dict.fromkeys(_PINNED, (True, False, False)),
    _VERIFIED: (False, True, False),
    _FILES: (False, False, True),
}


def _dry_run_marks_and_totals(c: httpx.Client, ns: str) -> None:
    _seed_old(c, ns)
    r = _apply(c, ns, _OLD)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["dry_run"] and d["matched"] == 10 and d["would_apply"] == 10 and not d["truncated"]
    assert _marks(d) == _OLD_MARKS
    assert d["protected"] == {"pinned": 2, "verified": 1, "has_files": 1}


def test_the_dry_run_marks_and_totals_pinned_verified_and_file_rows(
    writer: httpx.Client, ns: str
) -> None:
    """A preview of "everything tagged old" says which rows are pinned, verified or carry
    file rules, and totals each mark."""
    _dry_run_marks_and_totals(writer, ns)


def test_the_marks_hold_under_the_postgres_authority(
    writer: httpx.Client, ns: str, control_plane_url: str
) -> None:
    """With the rows' heads in Postgres the marks and totals are those of the heads."""
    health = httpx.get(f"{control_plane_url}/v1/health", timeout=10).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    _dry_run_marks_and_totals(writer, ns)


def test_predicates_false_leave_the_pinned_and_verified_rows_out(
    writer: httpx.Client, ns: str
) -> None:
    _seed_old(writer, ns)
    r = _apply(writer, ns, _OLD_UNPROTECTED)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["matched"] == 7 and sorted(_marks(d)) == sorted((*_PLAIN, _FILES))
    assert d["protected"] == {"pinned": 0, "verified": 0, "has_files": 1}

    # `true` keeps only the rows that carry the mark, and the predicates AND.
    only = {
        name: _apply(writer, ns, {"filter": {"tags_all": ["old"], name: True}}).json()
        for name in ("pinned", "verified", "has_files")
    }
    assert sorted(_marks(only["pinned"])) == sorted(_PINNED)
    assert list(_marks(only["verified"])) == [_VERIFIED]
    assert list(_marks(only["has_files"])) == [_FILES]
    without_files = {"tags_all": ["old"], "pinned": False, "verified": False, "has_files": False}
    d = _apply(writer, ns, {"filter": without_files}).json()
    assert sorted(_marks(d)) == sorted(_PLAIN)

    # Rows of which none carries both marks: zero rows, not an error.
    r = _apply(writer, ns, {"filter": {"tags_all": ["old"], "pinned": True, "verified": True}})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["matched"] == 0 and d["rows"] == []
    assert d["protected"] == {"pinned": 0, "verified": 0, "has_files": 0}

    # A predicate that only narrows is not a filter alone.
    r = _apply(writer, ns, {"filter": {"pinned": False}})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "VALIDATION_FAILED", r.text
    assert "at least one predicate that selects" in r.text


def test_applying_expires_seven_and_the_pinned_and_verified_rows_remain(
    writer: httpx.Client, ns: str
) -> None:
    """A bulk expire with `pinned: false` and `verified: false` writes the seven other
    rows and leaves the pinned and the verified rows as they were."""
    _seed_old(writer, ns)
    before = {
        key: _post(writer, "memory.get", _ident(ns, memory_key=key)).json() for key in _PROTECTED
    }
    d = _apply_reviewed(
        writer,
        _ident(
            ns,
            target=_OLD_UNPROTECTED,
            action="expire",
            expire={"ttl_seconds": 86400},
            reason="old notes",
            limit=50,
        ),
    )
    assert d["matched"] == 7 and d["applied"] == 7 and d["failed"] == 0 and d["refused"] == 0
    for key in (*_PLAIN, _FILES):
        got = _post(writer, "memory.get", _ident(ns, memory_key=key)).json()
        assert got["expires_at"] and got["expire_reason"] == "old notes", key
    for key in _PROTECTED:
        got = _post(writer, "memory.get", _ident(ns, memory_key=key)).json()
        assert got["found"] and got["expires_at"] is None and got["expire_reason"] == "", key
        assert got["version"] == before[key]["version"], key


def test_a_row_attested_for_an_earlier_content_is_not_verified(
    writer: httpx.Client, ns: str, ch_client
) -> None:
    _set(writer, ns, "fact", _text("fact"), ["old"])
    assert _post(writer, "memory.verify", _ident(ns, memory_key="fact")).json()["changed"] is True
    d = _apply(writer, ns, _OLD).json()
    assert _marks(d) == {"fact": (False, True, False)} and d["protected"]["verified"] == 1

    # Its value changes: the attestation is of the earlier content.
    version = _set(writer, ns, "fact", _text("fact"), ["old"])["version"]
    # A filter selects from ClickHouse's copy, which under Postgres holds the revision
    # once its publication lands, after the write answered.
    wait_until(
        lambda: (
            ch_client.query(
                "SELECT max(version) FROM loom.memory FINAL"
                " WHERE org = {o:String} AND namespace = {n:String} AND memory_key = 'fact'",
                parameters={"o": ORG, "n": ns},
            ).result_rows[0][0]
            >= version
        ),
        description="ClickHouse to hold the revision",
    )
    got = _post(writer, "memory.get", _ident(ns, memory_key="fact")).json()
    assert got["verified_by"] and got["verification"] == "stale"
    d = _apply(writer, ns, _OLD).json()
    assert _marks(d) == {"fact": _NONE} and d["protected"]["verified"] == 0
    kept = _apply(writer, ns, {"filter": {"tags_all": ["old"], "verified": False}}).json()
    assert list(_marks(kept)) == ["fact"]
    left_out = _apply(writer, ns, {"filter": {"tags_all": ["old"], "verified": True}}).json()
    assert left_out["matched"] == 0


def test_keys_and_search_targets_carry_the_marks(writer: httpx.Client, ns: str) -> None:
    _seed_old(writer, ns)
    keys = [_PINNED[0], _VERIFIED, _FILES, _PLAIN[0]]
    r = _apply(writer, ns, {"keys": keys})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["target"] == "keys" and _marks(d) == {key: _OLD_MARKS[key] for key in keys}
    assert d["protected"] == {"pinned": 1, "verified": 1, "has_files": 1}

    # The row's own text finds it; whatever else the search finds carries its marks too.
    pinned = _post(writer, "memory.get", _ident(ns, memory_key=_PINNED[0])).json()["value"]
    r = _apply(writer, ns, {"search": {"query": pinned}}, limit=20)
    assert r.status_code == 200, r.text
    d = r.json()
    marks = _marks(d)
    assert d["target"] == "search" and marks[_PINNED[0]] == (True, False, False)
    assert marks == {key: _OLD_MARKS.get(key, _NONE) for key in marks}
    assert d["protected"] == {
        "pinned": sum(m[0] for m in marks.values()),
        "verified": sum(m[1] for m in marks.values()),
        "has_files": sum(m[2] for m in marks.values()),
    }
    # A `keys` or `search` target has no predicate.
    r = _apply(writer, ns, {"keys": keys, "pinned": False})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "VALIDATION_FAILED", r.text


def test_a_row_pinned_after_the_preview_is_left_out_by_the_enforcing_call(
    writer: httpx.Client, ns: str
) -> None:
    """The enforcing call names the previewed rows at their versions: a row pinned since
    the preview has a new head and is refused, and the other rows are written."""
    from tests.integration._eventually import wait_until

    for key in ("a", "b", "c"):
        _set(writer, ns, key, _text(key), ["old"])
    target = {"filter": {"tags_all": ["old"], "pinned": False}}

    def selecting_all() -> dict | None:
        answer = _apply(writer, ns, target).json()
        return answer if sorted(_marks(answer)) == ["a", "b", "c"] else None

    # A filter reads ClickHouse's copies, which under the Postgres authority hold a write
    # once its flush lands, a moment after it answered (docs/architecture/
    # storage-authority.md): the preview is read again until it selects the three.
    preview = wait_until(selecting_all, description="the preview to select a, b and c")
    assert preview["would_apply"] == 3

    value = _post(writer, "memory.get", _ident(ns, memory_key="b")).json()["value"]
    pin = _ident(
        ns, memory_key="b", value=value, memory_type="semantic", tags=["old"], classify=False
    )
    assert _post(writer, "memory.pin", pin).json()["pinned"] is True

    r = _apply(writer, ns, {"rows": _rows_of(preview)}, dry_run=False, limit=None)
    assert r.status_code == 200, r.text
    d = r.json()
    by_key = {row["memory_key"]: row for row in d["rows"]}
    assert sorted(by_key) == ["a", "b", "c"] and d["applied"] == 2 and d["refused"] == 1
    assert (by_key["b"]["status"], by_key["b"]["detail"]) == ("refused", _CHANGED_SINCE_PREVIEW)
    assert by_key["b"]["pinned"] is True
    assert _post(writer, "memory.get", _ident(ns, memory_key="b")).json()["found"]
    for key in ("a", "c"):
        assert not _post(writer, "memory.get", _ident(ns, memory_key=key)).json()["found"]


@pytest.mark.slow
def test_a_dry_run_of_1000_rows_carries_the_marks_inside_the_ops_budget(
    writer: httpx.Client, ns: str
) -> None:
    """1,000 matching rows, every fourth pinned and every fifth with file rules: one dry
    run at the op's row cap marks each row and answers inside the op's budget."""
    from server.settings.catalog import OP_BUDGETS_P99_MS

    entries = [
        {
            "memory_key": f"bulk_{i:04d}",
            "value": _text(f"bulk_{i:04d}"),
            "tags": ["old"],
            "pinned": i % 4 == 0,
            "files": ["src/app.py"] if i % 5 == 0 else [],
        }
        for i in range(1000)
    ]
    for start in range(0, 1000, 250):
        r = writer.post(
            "/v1/memory.bulk_set",
            json=_ident(ns, entries=entries[start : start + 250]),
            timeout=300.0,
        )
        assert r.status_code == 200 and len(r.json()["written"]) == 250, r.text

    assert _apply(writer, ns, _OLD, limit=1000).status_code == 200  # warm the caches
    started = time.perf_counter()
    r = _apply(writer, ns, _OLD, limit=1000)
    took_ms = (time.perf_counter() - started) * 1000
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["matched"] == 1000 and d["would_apply"] == 1000 and not d["truncated"]
    expected = {e["memory_key"]: (e["pinned"], False, bool(e["files"])) for e in entries}
    assert _marks(d) == expected
    assert d["protected"] == {"pinned": 250, "verified": 0, "has_files": 200}
    assert took_ms < OP_BUDGETS_P99_MS["memory.apply"], took_ms


# ---------------------------------------------------------------- writes racing a call

_ROW_CHANGED = "PRECONDITION_FAILED: the row changed during the call"
_CHANGED_SINCE_PREVIEW = "PRECONDITION_FAILED: the row changed since the preview"
_NOT_FOUND = "NOT_FOUND: no live memory of this key under this identity"
# Sends of one update: a 503 names the wait before the next.
_UPDATE_SENDS = 20
# An enforcing call writes its rows one at a time: 1,000 of them on a loaded host.
_CALL_S = 1800.0


async def _seed_tagged(c: httpx.AsyncClient, ns: str, keys: list[str], tag: str) -> None:
    for start in range(0, len(keys), 250):
        entries = [{"memory_key": k, "value": _text(k), "tags": [tag]} for k in keys[start:][:250]]
        body = _ident(ns, entries=entries)
        r = await past_rate_limit(lambda b=body: c.post("/v1/memory.bulk_set", json=b))
        assert r.status_code == 200 and len(r.json()["written"]) == len(entries), r.text


async def _update(c: httpx.AsyncClient, ns: str, key: str, tag: str) -> str | None:
    """Set `key` to a new value, sending again an update answered 503 (a write that lost
    the key to another one). The value when the update answered 200, else None."""
    value = _text(key)
    body = _ident(
        ns, memory_key=key, value=value, memory_type="semantic", tags=[tag], classify=False
    )
    for _ in range(_UPDATE_SENDS):
        r = await past_rate_limit(lambda: c.post("/v1/memory.set", json=body))
        if r.status_code == 200:
            return value
        assert r.status_code == 503, r.text
        await asyncio.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    return None


_RACED_ACTIONS = {
    "label": {"action": "label", "label": {"tags": ["reviewed"]}},
    "delete": {"action": "delete"},
}


async def _apply_while_updating(
    control_plane_url: str,
    mint_test_token,
    ns: str,
    *,
    keys: list[str],
    raced: list[str],
    target,
    action: str = "label",
) -> dict:
    """Seed `keys` under the tag `old`, preview `action` (a label or a delete) of them by
    `target`, then send the previewed rows in one enforcing call while a second client
    updates the value of each key of `raced`. Asserts what holds under any interleaving: no
    update that answered 200 is lost, and no row of the call failed."""
    headers = {
        "Authorization": "Bearer "
        + mint_test_token(org=ORG, namespaces=["*"], roles=["writer"], subject="w1")
    }
    async with (
        httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=_CALL_S) as first,
        httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=_CALL_S) as second,
    ):
        await _seed_tagged(first, ns, keys, "old")
        preview_body = _ident(
            ns,
            target=target,
            reason="reviewed",
            **_RACED_ACTIONS[action],
            **({} if "keys" in target else {"limit": len(keys)}),
        )
        preview = await past_rate_limit(lambda: first.post("/v1/memory.apply", json=preview_body))
        assert preview.status_code == 200, preview.text
        body = _enforcing(preview_body, _rows_of(preview.json()))
        assert len(body["target"]["rows"]) == len(keys)

        async def updates() -> dict[str, str | None]:
            return {key: await _update(second, ns, key, "old") for key in raced}

        applied, updated = await asyncio.gather(
            past_rate_limit(lambda: first.post("/v1/memory.apply", json=body)), updates()
        )
        assert applied.status_code == 200, applied.text
        d = applied.json()
        assert d["matched"] == len(keys) and d["failed"] == 0, d
        assert d["applied"] + d["refused"] + d["noop"] == d["matched"], d
        for row in d["rows"]:
            assert row["status"] in ("applied", "refused"), row
            if row["status"] == "refused":
                # An update that landed before the call read the head, or under it.
                assert row["detail"] in (_ROW_CHANGED, _CHANGED_SINCE_PREVIEW), row
        assert any(value is not None for value in updated.values())
        for key, value in updated.items():
            if value is None:
                continue  # no update of this key answered 200
            got = (await first.post("/v1/memory.get", json=_ident(ns, memory_key=key))).json()
            assert got["found"] and got["value"] == value, key
        # A row no other write touched carries the label, or is gone.
        quiet = next(k for k in keys if k not in raced)
        got = (await first.post("/v1/memory.get", json=_ident(ns, memory_key=quiet))).json()
        if action == "delete":
            assert not got["found"], got
        else:
            assert sorted(got["tags"]) == ["old", "reviewed"], got
        return d


async def test_a_row_edited_during_an_apply_is_not_overwritten(
    control_plane_url: str, mint_test_token, ns: str
) -> None:
    """200 keys labelled in one call while a second client updates the value of the last
    20: a label built from the head the call resolved never lands above an update, which
    would put the earlier value back."""
    keys = [f"note_{i:03d}" for i in range(200)]
    await _apply_while_updating(
        control_plane_url, mint_test_token, ns, keys=keys, raced=keys[-20:], target={"keys": keys}
    )


@pytest.mark.slow
async def test_a_thousand_rows_with_writes_racing_apply_nothing_over_a_newer_head(
    control_plane_url: str, mint_test_token, ns: str
) -> None:
    """1,000 rows under one tag, labelled by filter in one call at the op's row cap while
    a second client updates every tenth key: every update that answered 200 is the value
    read back, every row is accounted for and none failed."""
    keys = [f"bulk_{i:04d}" for i in range(1000)]
    await _apply_while_updating(
        control_plane_url,
        mint_test_token,
        ns,
        keys=keys,
        raced=keys[::10],
        target={"filter": {"tags_all": ["old"]}},
    )


async def test_rows_deleted_while_a_client_updates_them_keep_every_update_under_postgres(
    control_plane_url: str, mint_test_token, ns: str
) -> None:
    """200 keys deleted in one call under Postgres while a second client updates every tenth
    key: every update that answered 200 is the value read back, and no row failed. Most
    updates land before the call reaches their key; test_pg_authority.py holds a delete at
    its commit to cover a write landing between its read and its tombstone."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        health = (await c.get("/v1/health")).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    keys = [f"note_{i:03d}" for i in range(200)]
    await _apply_while_updating(
        control_plane_url,
        mint_test_token,
        ns,
        keys=keys,
        raced=keys[::10],
        target={"keys": keys},
        action="delete",
    )


# ---------------------------------------------------------------- bound to its preview

_LABEL = {"action": "label", "reason": "reviewed", "label": {"tags": ["reviewed"]}}


def _get(c: httpx.Client, ns: str, key: str, **identity) -> dict:
    return _post(c, "memory.get", _ident(ns, memory_key=key, **identity)).json()


def _preview(c: httpx.Client, ns: str, keys: list[str], **action) -> dict:
    r = _post(c, "memory.apply", _ident(ns, target={"keys": keys}, **(action or _LABEL)))
    assert r.status_code == 200, r.text
    return r.json()


def _send(c: httpx.Client, ns: str, rows: list[dict], **more) -> dict:
    """An enforcing call over `rows`: a label, or the action `more` names."""
    body = {**_LABEL, **more} if "action" not in more else more
    r = _post(c, "memory.apply", _ident(ns, target={"rows": rows}, dry_run=False, **body))
    assert r.status_code == 200, r.text
    return r.json()


def _by_key(answer: dict) -> dict[str, dict]:
    return {row["memory_key"]: row for row in answer["rows"]}


def test_a_row_changed_since_the_preview_is_refused_and_the_rest_apply(
    writer: httpx.Client, ns: str
) -> None:
    """A row edited between the preview and the enforcing call keeps its edit: it is
    refused with the version a new preview would show, and the other rows are deleted."""
    for key in ("a", "b", "c"):
        _set(writer, ns, key, _text(key), ["old"])
    preview = _preview(writer, ns, ["a", "b", "c"], action="delete", reason="old notes")
    edited = _text("b")
    _set(writer, ns, "b", edited, ["old"])

    d = _send(writer, ns, _rows_of(preview), action="delete", reason="old notes")
    rows = _by_key(d)
    assert [row["memory_key"] for row in d["rows"]] == ["a", "b", "c"]  # in the order sent
    assert (d["target"], d["matched"], d["applied"], d["refused"]) == ("rows", 3, 2, 1)
    assert not d["truncated"] and d["failed"] == 0
    assert (rows["b"]["status"], rows["b"]["detail"]) == ("refused", _CHANGED_SINCE_PREVIEW)
    head = _get(writer, ns, "b")
    assert head["found"] and head["value"] == edited
    assert rows["b"]["version_text"] == str(head["version"])
    assert rows["b"]["version_text"] != _by_key(preview)["b"]["version_text"]
    for key in ("a", "c"):
        assert rows[key]["status"] == "applied" and not _get(writer, ns, key)["found"]


def test_a_row_pinned_or_verified_since_the_preview_is_refused(
    writer: httpx.Client, ns: str
) -> None:
    """A pin and an attestation each write a new head: the row a person protected after
    the preview is refused with its mark, and it gets no expiry."""
    for key in ("pin", "verify", "plain"):
        _set(writer, ns, key, _text(key), ["old"])
    expire = {"action": "expire", "reason": "old notes", "expire": {"ttl_seconds": 86400}}
    preview = _preview(writer, ns, ["pin", "verify", "plain"], **expire)
    assert preview["would_apply"] == 3 and preview["protected"]["pinned"] == 0

    value = _get(writer, ns, "pin")["value"]
    pin = _ident(
        ns, memory_key="pin", value=value, memory_type="semantic", tags=["old"], classify=False
    )
    assert _post(writer, "memory.pin", pin).json()["pinned"] is True
    assert _post(writer, "memory.verify", _ident(ns, memory_key="verify")).json()["changed"]

    d = _send(writer, ns, _rows_of(preview), **expire)
    rows = _by_key(d)
    assert (d["applied"], d["refused"]) == (1, 2)
    for key, mark in (("pin", "pinned"), ("verify", "verified")):
        assert (rows[key]["status"], rows[key]["detail"]) == ("refused", _CHANGED_SINCE_PREVIEW)
        assert rows[key][mark] is True
        assert _get(writer, ns, key)["expires_at"] is None, key
    assert d["protected"] == {"pinned": 1, "verified": 1, "has_files": 0}
    assert rows["plain"]["status"] == "applied" and _get(writer, ns, "plain")["expires_at"]


def test_a_row_erased_since_the_preview_is_refused_as_not_found(
    writer: httpx.Client, ns: str
) -> None:
    for key in ("gone", "kept"):
        _set(writer, ns, key, _text(key), ["old"])
    preview = _preview(writer, ns, ["gone", "kept"])
    assert _post(writer, "memory.delete", _ident(ns, memory_key="gone")).status_code == 200

    d = _send(writer, ns, _rows_of(preview))
    rows = _by_key(d)
    # The row with no live head is listed and refused, and is not matched.
    assert (d["matched"], d["applied"], d["refused"]) == (1, 1, 1)
    assert rows["gone"] == {
        "memory_key": "gone",
        "memory_id": "",
        "agent": "t",
        "user_id": "-",
        "session_id": "-",
        "status": "refused",
        "version": None,
        "version_text": "",
        "detail": _NOT_FOUND,
        "pinned": False,
        "verified": False,
        "has_files": False,
        "confidence": None,
        "confidence_after": None,
    }
    assert rows["kept"]["status"] == "applied"
    assert sorted(_get(writer, ns, "kept")["tags"]) == ["old", "reviewed"]


def _stated(row: dict) -> tuple:
    """A row's status and the two confidences; a row that lacks either key fails here."""
    return row["status"], row["confidence"], row["confidence_after"]


def test_a_demote_dry_run_answers_the_confidence_before_and_after_and_writes_nothing(
    writer: httpx.Client, ns: str
) -> None:
    """A preview of a demotion answers each row's confidence and the one the demotion
    leaves it, and writes nothing; the enforcing call answers the same two values for
    the rows it writes. A row its lock refuses and a row of another action state
    neither."""
    keys = ["a", "b", "locked"]
    for key in keys:
        body = _ident(
            ns,
            memory_key=key,
            value=_text(key),
            memory_type="semantic",
            confidence=0.8,
            classify=False,
        )
        assert _post(writer, "memory.set", body).status_code == 200
    lock = _ident(ns, memory_key="locked", mode="read_only", reason="hold")
    assert _post(writer, "memory.lock", lock).json()["locked"] is True
    versions = {key: _get(writer, ns, key)["version_text"] for key in keys}

    demote = {"action": "demote", "reason": "aging", "demote": {"confidence_factor": 0.5}}
    preview = _preview(writer, ns, keys, **demote)
    rows = _by_key(preview)
    assert _stated(rows["a"]) == _stated(rows["b"]) == ("would_apply", 0.8, 0.4)
    assert _stated(rows["locked"]) == ("refused", None, None)
    for key in keys:
        head = _get(writer, ns, key)
        assert head["version_text"] == versions[key], key
        assert abs(head["confidence"] - 0.8) < 1e-3, key

    written = _by_key(_send(writer, ns, _rows_of(preview), **demote))
    assert sorted(written) == ["a", "b"]
    for key in ("a", "b"):
        assert _stated(written[key]) == ("applied", 0.8, 0.4)
        assert abs(_get(writer, ns, key)["confidence"] - 0.4) < 1e-3, key

    labelled = _preview(writer, ns, keys)
    assert [row["memory_key"] for row in labelled["rows"]] == keys
    assert all(_stated(row)[1:] == (None, None) for row in labelled["rows"])


def test_six_hundred_rows_with_long_keys_are_each_read_and_answered(
    writer: httpx.Client, ns: str
) -> None:
    """600 keys of 300 bytes are more than one statement parameter carries: the call
    reads them in parts, answers every row in the order sent, and finds the one that
    has a live head."""
    keys = [f"{i:04d}".ljust(300, "k") for i in range(600)]
    _set(writer, ns, keys[-1], _text("long"), ["old"])

    d = _send(writer, ns, [{"memory_key": key, "version": "1"} for key in keys])
    assert (d["matched"], d["refused"], d["would_apply"]) == (1, 600, 0)
    assert [row["memory_key"] for row in d["rows"]] == keys
    assert {row["detail"] for row in d["rows"][:-1]} == {_NOT_FOUND}
    assert d["rows"][-1]["detail"] == _CHANGED_SINCE_PREVIEW


def _never_written(c: httpx.Client, ns: str) -> dict:
    """The row a `rows` call answers for a key nobody wrote, without its key."""
    d = _send(c, ns, [{"memory_key": "never-written", "version": "1"}])
    (row,) = d["rows"]
    assert d["matched"] == 0 and row["detail"] == _NOT_FOUND
    return {name: value for name, value in row.items() if name != "memory_key"}


def test_a_row_of_another_agent_or_user_answers_as_not_found(writer: httpx.Client, ns: str) -> None:
    """A key held under another agent, user or session is named at its true version by
    a call of agent `t`: the answer is the one a key nobody wrote gets, and the rows are
    not written. Read by id, or with an axis open, the call would reach them."""
    held = {
        "by-agent": {"agent": "someone-else"},
        "by-user": {"user_id": "u-2"},
        "by-session": {"session_id": "s-2"},
    }
    before = {}
    for key, identity in held.items():
        body = _ident(ns, memory_key=key, value=_text(key), tags=["old"], classify=False)
        assert _post(writer, "memory.set", {**body, **identity}).status_code == 200
        before[key] = _get(writer, ns, key, **identity)
        assert before[key]["found"], key
    rows = [{"memory_key": key, "version": str(before[key]["version"])} for key in held]

    d = _send(writer, ns, rows)
    assert (d["matched"], d["applied"], d["refused"]) == (0, 0, 3)
    unknown = _never_written(writer, ns)
    for row in d["rows"]:
        assert {name: value for name, value in row.items() if name != "memory_key"} == unknown
    for key, identity in held.items():
        after = _get(writer, ns, key, **identity)
        assert (after["version"], after["tags"]) == (before[key]["version"], ["old"]), key

    # The same rows under the identity that holds them apply.
    mine = _post(
        writer,
        "memory.apply",
        _ident(ns, user_id="u-2", target={"rows": [rows[1]]}, dry_run=False, **_LABEL),
    ).json()
    assert mine["applied"] == 1
    # An open user or session axis would read another user's row: refused before any read.
    for axis in ("user_id", "session_id"):
        r = _post(
            writer,
            "memory.apply",
            _ident(ns, **{axis: "*"}, target={"rows": rows}, dry_run=False, **_LABEL),
        )
        assert r.status_code == 422 and "read under one identity" in r.text, r.text


def test_a_key_of_another_namespace_answers_as_not_found(writer: httpx.Client, ns: str) -> None:
    """A key that lives in another namespace of the org, named at its true version: the
    answer is the one a key nobody wrote gets, never a 403, and the row is not written."""
    elsewhere = f"{ns}-other"
    _set(writer, elsewhere, "theirs", _text("theirs"), ["old"])
    before = _get(writer, elsewhere, "theirs")
    d = _send(writer, ns, [{"memory_key": "theirs", "version": str(before["version"])}])
    (row,) = d["rows"]
    assert (d["matched"], d["refused"]) == (0, 1)
    assert {name: value for name, value in row.items() if name != "memory_key"} == (
        _never_written(writer, ns)
    )
    after = _get(writer, elsewhere, "theirs")
    assert (after["version"], after["tags"]) == (before["version"], ["old"])


def test_a_version_above_two_to_the_fifty_third_sent_as_text_applies(
    writer: httpx.Client, ns: str
) -> None:
    """A version is a nanosecond integer above 2^53: its decimal text names the head
    exactly, and so does the integer; the number a double rounds it to does not."""
    for key in ("as-text", "as-number", "rounded"):
        _set(writer, ns, key, _text(key), ["old"])
    preview = _by_key(_preview(writer, ns, ["as-text", "as-number", "rounded"]))
    for row in preview.values():
        assert int(row["version_text"]) == row["version"] > 2**53
    exact = int(preview["rounded"]["version_text"])
    rounded = int(float(exact))
    rows = [
        {"memory_key": "as-text", "version": preview["as-text"]["version_text"]},
        {"memory_key": "as-number", "version": int(preview["as-number"]["version_text"])},
        {"memory_key": "rounded", "version": rounded},
    ]
    d = _by_key(_send(writer, ns, rows))
    assert d["as-text"]["status"] == "applied" and d["as-number"]["status"] == "applied"
    assert int(d["as-text"]["version_text"]) == d["as-text"]["version"]
    assert d["as-text"]["version_text"] == str(_get(writer, ns, "as-text")["version"])
    if rounded != exact:  # one version in 256 is a double
        assert (d["rounded"]["status"], d["rounded"]["detail"]) == (
            "refused",
            _CHANGED_SINCE_PREVIEW,
        )
    # Anything but a version number is refused before a read.
    r = _post(
        writer,
        "memory.apply",
        _ident(ns, target={"rows": [{"memory_key": "as-text", "version": "1e3"}]}, **_LABEL),
    )
    assert r.status_code == 422, r.text


def test_the_same_call_again_writes_nothing(writer: httpx.Client, ns: str) -> None:
    """The enforcing call sent a second time, with no idempotency key: each row has
    moved, is gone or is already as asked, and no version is written."""
    for key in ("a", "b"):
        _set(writer, ns, key, _text(key), ["old"])
    _set(writer, ns, "tagged", _text("tagged"), ["old", "reviewed"])
    rows = _rows_of(_preview(writer, ns, ["a", "b", "tagged"]))
    first = _by_key(_send(writer, ns, rows))
    assert [first[key]["status"] for key in ("a", "b", "tagged")] == ["applied", "applied", "noop"]
    versions = {key: _get(writer, ns, key)["version"] for key in ("a", "b", "tagged")}

    again = _send(writer, ns, rows)
    by_key = _by_key(again)
    assert (again["applied"], again["refused"], again["noop"]) == (0, 2, 1)
    for key in ("a", "b"):
        assert (by_key[key]["status"], by_key[key]["detail"]) == ("refused", _CHANGED_SINCE_PREVIEW)
    assert by_key["tagged"]["status"] == "noop"
    assert {key: _get(writer, ns, key)["version"] for key in versions} == versions

    # A delete sent again finds its rows gone.
    delete = {"action": "delete", "reason": "old notes"}
    rows = _rows_of(_preview(writer, ns, ["a", "b"], **delete))
    assert _send(writer, ns, rows, **delete)["applied"] == 2
    gone = _send(writer, ns, rows, **delete)
    assert (gone["matched"], gone["applied"], gone["refused"]) == (0, 0, 2)
    assert {row["detail"] for row in gone["rows"]} == {_NOT_FOUND}


def test_the_same_idempotency_key_returns_the_stored_answer(writer: httpx.Client, ns: str) -> None:
    """`memory.apply` is idempotent: the enforcing call repeated under one
    Idempotency-Key answers what the first one answered, `applied` rows included, and
    runs nothing; the key with another body is refused."""
    for key in ("a", "b"):
        _set(writer, ns, key, _text(key), ["old"])
    rows = _rows_of(_preview(writer, ns, ["a", "b"]))
    body = _ident(ns, target={"rows": rows}, dry_run=False, **_LABEL)
    headers = {"Idempotency-Key": f"apply-{uuid.uuid4().hex}"}

    first = writer.post("/v1/memory.apply", json=body, headers=headers)
    assert first.status_code == 200 and first.json()["applied"] == 2, first.text
    versions = {key: _get(writer, ns, key)["version"] for key in ("a", "b")}

    second = writer.post("/v1/memory.apply", json=body, headers=headers)
    assert second.status_code == 200, second.text
    assert second.json()["rows"] == first.json()["rows"] and second.json()["applied"] == 2
    assert {key: _get(writer, ns, key)["version"] for key in versions} == versions

    other = writer.post("/v1/memory.apply", json={**body, "reason": "another"}, headers=headers)
    assert other.status_code == 409, other.text
    assert other.json()["detail"]["code"] == "IDEMPOTENT_CONFLICT"


def test_one_failing_row_leaves_the_others_applied_and_reported(
    writer: httpx.Client, ns: str
) -> None:
    """Rows that cannot be written sit between rows that can: a locked row, a row that
    changed, a key with no row. Each is reported in the order sent with its own reason,
    the rows around them are deleted, and nothing is rolled back."""
    keys = ["first", "locked", "second", "changed", "third"]
    for key in keys:
        _set(writer, ns, key, _text(key), ["old"])
    delete = {"action": "delete", "reason": "old notes"}
    rows = _rows_of(_preview(writer, ns, keys, **delete))
    rows.insert(3, {"memory_key": "absent", "version": "1"})
    lock = _ident(ns, memory_key="locked", mode="no_delete", reason="audit")
    assert _post(writer, "memory.lock", lock).json()["locked"]
    locked_at = str(_get(writer, ns, "locked")["version"])
    rows[1] = {"memory_key": "locked", "version": locked_at}  # named at its locked head
    _set(writer, ns, "changed", _text("changed"), ["old"])

    d = _send(writer, ns, rows, **delete)
    assert [(row["memory_key"], row["status"]) for row in d["rows"]] == [
        ("first", "applied"),
        ("locked", "refused"),
        ("second", "applied"),
        ("absent", "refused"),
        ("changed", "refused"),
        ("third", "applied"),
    ]
    details = {row["memory_key"]: row["detail"] for row in d["rows"]}
    assert details["locked"].startswith("locked no_delete: audit")
    assert (details["absent"], details["changed"]) == (_NOT_FOUND, _CHANGED_SINCE_PREVIEW)
    assert (d["matched"], d["applied"], d["refused"], d["failed"]) == (5, 3, 3, 0)
    for key in ("first", "second", "third"):
        assert not _get(writer, ns, key)["found"], key
    for key in ("locked", "changed"):
        assert _get(writer, ns, key)["found"], key


async def test_one_set_of_rows_applied_by_two_callers_at_once_applies_each_row_once(
    control_plane_url: str, mint_test_token, ns: str
) -> None:
    """Two clients send one set of previewed rows at the same moment. Each row is
    `applied` in exactly one answer and `refused` or `noop` in the other, and holds one
    version above the previewed one: a label written twice would hold two."""
    keys = [f"both_{i:02d}" for i in range(8)]
    headers = {
        "Authorization": "Bearer "
        + mint_test_token(org=ORG, namespaces=["*"], roles=["writer"], subject="w1")
    }
    async with (
        httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=_CALL_S) as first,
        httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=_CALL_S) as second,
    ):
        await _seed_tagged(first, ns, keys, "old")
        preview_body = _ident(ns, target={"keys": keys}, **_LABEL)
        preview = (await first.post("/v1/memory.apply", json=preview_body)).json()
        body = _enforcing(preview_body, _rows_of(preview))
        assert len(body["target"]["rows"]) == len(keys)

        answers = await asyncio.gather(
            *(
                past_rate_limit(lambda c=client: c.post("/v1/memory.apply", json=body))
                for client in (first, second)
            )
        )
        assert [r.status_code for r in answers] == [200, 200], [r.text for r in answers]
        one, two = (_by_key(r.json()) for r in answers)
        for key in keys:
            statuses = sorted((one[key]["status"], two[key]["status"]))
            assert statuses[0] == "applied" and statuses[1] in ("noop", "refused"), (key, statuses)
            written = one[key] if one[key]["status"] == "applied" else two[key]
            history = (
                await first.post("/v1/memory.history", json=_ident(ns, memory_key=key))
            ).json()
            versions = [v["version_text"] for v in history["rows"]]
            # the seeded version and the one label, which is the head
            assert len(versions) == 2 and written["version_text"] in versions, (key, versions)
            got = (await first.post("/v1/memory.get", json=_ident(ns, memory_key=key))).json()
            assert str(got["version"]) == written["version_text"]
            assert sorted(got["tags"]) == ["old", "reviewed"]


def test_an_apply_interrupted_after_half_its_rows_finishes_on_the_same_call(
    writer: httpx.Client, ns: str
) -> None:
    """An enforcing call writes its rows in the order sent, one at a time, and rolls
    nothing back, so a call cut after its first half leaves what a call of that half
    leaves. The whole body sent again reports the first half as refused or `noop`,
    applies the second half, and writes no row twice."""
    keys = [f"half_{i:02d}" for i in range(8)]
    for key in keys:
        _set(writer, ns, key, _text(key), ["old"])
    rows = _rows_of(_preview(writer, ns, keys))
    assert _send(writer, ns, rows[:4])["applied"] == 4  # what the cut call wrote
    after_cut = {key: _get(writer, ns, key)["version"] for key in keys[:4]}

    whole = _send(writer, ns, rows)
    statuses = [row["status"] for row in whole["rows"]]
    assert all(status in ("refused", "noop") for status in statuses[:4]), statuses
    assert statuses[4:] == ["applied"] * 4 and whole["failed"] == 0
    assert {key: _get(writer, ns, key)["version"] for key in keys[:4]} == after_cut
    for key in keys:
        assert sorted(_get(writer, ns, key)["tags"]) == ["old", "reviewed"], key


@pytest.mark.slow
async def test_a_thousand_rows_are_applied_once_and_their_heads_are_read_in_two_statements(
    control_plane_url: str, mint_test_token, ns: str
) -> None:
    """1,000 rows previewed by filter, then sent: a dry run that names them reads their
    heads in one bulk read (a locate and a fetch) and answers inside the op's budget,
    the enforcing call applies every row, and the same call again writes no version."""
    from server.settings.catalog import OP_BUDGETS_P99_MS

    keys = [f"bulk_{i:04d}" for i in range(1000)]
    headers = {
        "Authorization": "Bearer "
        + mint_test_token(org=ORG, namespaces=["*"], roles=["writer"], subject="w1")
    }
    async with httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=_CALL_S) as c:
        await _seed_tagged(c, ns, keys, "old")
        preview_body = _ident(ns, target={"filter": {"tags_all": ["old"]}}, limit=1000, **_LABEL)

        async def call(body: dict) -> dict:
            r = await past_rate_limit(lambda: c.post("/v1/memory.apply", json=body))
            assert r.status_code == 200, r.text
            return r.json()

        preview = await call(preview_body)
        rows = _rows_of(preview)
        assert len(rows) == 1000 and not preview["truncated"]
        named = _enforcing(preview_body, rows)

        await call({**named, "dry_run": True})  # warm the caches
        started = time.perf_counter()
        dry = await call({**named, "dry_run": True})
        took_ms = (time.perf_counter() - started) * 1000
        assert (dry["target"], dry["matched"], dry["would_apply"]) == ("rows", 1000, 1000)
        assert [row["memory_key"] for row in dry["rows"]] == [row["memory_key"] for row in rows]
        assert took_ms < OP_BUDGETS_P99_MS["memory.apply"], took_ms

        started = time.perf_counter()
        applied = await call(named)
        print(f"enforcing call of 1000 rows: {time.perf_counter() - started:.1f} s")
        assert (applied["applied"], applied["refused"], applied["failed"]) == (1000, 0, 0)
        written = {row["memory_key"]: row["version_text"] for row in applied["rows"]}

        again = await call(named)
        assert (again["applied"], again["refused"], again["failed"]) == (0, 1000, 0)
        assert {row["detail"] for row in again["rows"]} == {_CHANGED_SINCE_PREVIEW}
        # Every head is still the version the first call wrote.
        assert {row["memory_key"]: row["version_text"] for row in again["rows"]} == written
