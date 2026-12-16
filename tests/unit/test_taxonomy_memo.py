"""Namespace.taxonomy is remembered per process and published for the other processes,
both keyed by the namespace's newest memory, map and decision versions
(`identity.memo_versions`) and the top-N arguments, and the memo expires after five
minutes so the communities (their own table) are not frozen. Four FINAL scans (tens of
MB on a large namespace) per Graph open become one per change of the namespace, a
person's identity decision included.

Its entities are summed per cluster of the namespace's identity, and hidden names are
left out of them and of the communities. An answer an identity read left on the names as
written is served, and neither remembered nor published."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.identity.api.models_namespace_catalog import (
    NamespaceTaxonomyInput,
    NamespaceTaxonomyOutput,
)
from server.identity.app import namespace_catalog as ns_handlers
from server.memory.app import identity as identity_app
from server.observability import degradations
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, identity_has_time

_AT = datetime(2026, 1, 1, tzinfo=UTC)


class _Namespace:
    """One namespace as the taxonomy reads it: its versions, its entities ranked by rows
    (`ranked`), the alias map's joins, the names a `not_entity` hides, a stored
    communities pass, and the state rows published for the other processes."""

    def __init__(self, ranked: list[tuple[str, int]] | None = None) -> None:
        self.versions = {"v": 41, "mv": 7, "dv": 0}
        self.ranked = ranked if ranked is not None else [("lane-1", 2)]
        self.joins: dict[str, str] = {}
        self.hidden: set[str] = set()
        self.communities: list[dict[str, Any]] = []
        self.published: dict[str, str] = {}
        # Whether the namespace's identity key landed within the window, the statements
        # that fail, and whether each read of the versions was sequential.
        self.in_window = False
        self.down: list[str] = []
        self.version_modes: list[bool] = []
        self.ch = RecordingCH()

    @property
    def scans(self) -> int:
        return len(self.ch.statements("SELECT 'tag' AS kind"))

    def _client(self) -> RecordingCH:
        def versions(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
            self.version_modes.append(sequential_reads_active())
            return [dict(self.versions)]

        def keys(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"key": k} for k in params["keys"]] if self.in_window else []

        def fails(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
            raise RuntimeError("down")

        def scans(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [
                {"kind": "tag", "value": "ops", "count": 3},
                *(
                    {"kind": "entity", "value": v, "count": n}
                    for v, n in self.ranked[: params["nent"]]
                ),
                {"kind": "type", "value": "semantic", "count": 5},
                {"kind": "count", "value": "", "count": 5},
            ]

        def forward(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [
                {
                    "mention_text": m,
                    "canonical_text": self.joins[m],
                    "strategy": "exact",
                    "confidence": 1.0,
                    "created_at": _AT,
                }
                for m in params["names"]
                if m in self.joins
            ]

        def members(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [
                {"canonical_text": c, "mention_text": m, "inner_rows": 0}
                for m, c in self.joins.items()
                if c in params["heads"]
            ]

        def decisions(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [
                {
                    "decision_id": f"hide-{n}",
                    "kind": "not_entity",
                    "entity": n,
                    "other": "",
                    "keep": "",
                    "actor": "human:ana",
                    "decided_at": _AT,
                    "revoked_at": None,
                    "version": 1,
                }
                for n in params["names"]
                if n in self.hidden
            ]

        def hidden(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"name": n} for n in params["names"] if n in self.hidden]

        def community_ids(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
            return [
                {"community_id": c["community_id"], "size": c["size"], "computed_at": _AT}
                for c in self.communities
            ]

        ch = RecordingCH()
        for needle in self.down:
            ch.on(needle, fails)
        return (
            ch.on("max(version) FROM loom.memory", versions)
            .on("SELECT 'tag' AS kind", scans)
            .on("namespace_write_keys", keys)
            .on("SELECT mention_text, canonical_text, strategy", forward)
            .on("member_rows", members)
            .on("SELECT DISTINCT name FROM loom.entity_decisions", hidden)
            .on("FROM loom.entity_decisions", decisions)
            .on("FROM loom.entity_degree", [])
            .on("arraySlice", lambda _s, _p: list(self.communities))
            .on("AS latest", community_ids)
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _Namespace:
        published = self.published

        class _Repo:
            async def get_state(self, org: str, ns: str, key: str) -> str:
                return published.get(key, "")

            async def set_state(
                self, org: str, ns: str, key: str, value: str, detail: str = ""
            ) -> None:
                published[key] = value

        self.ch = self._client()
        monkeypatch.setattr(ns_handlers, "get_client", lambda: self.ch)
        monkeypatch.setattr("server.code.app.reads.code_index", _Repo)
        return self


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    ns_handlers.reset_taxonomy_cache()
    identity_has_time(monkeypatch)


async def _taxonomy(**kw: Any) -> NamespaceTaxonomyOutput:
    inp = NamespaceTaxonomyInput(org="o", namespace="n", **{"top_n_communities": 0, **kw})
    return await ns_handlers.handle_namespace_taxonomy(inp)


async def test_same_versions_are_answered_from_the_memo(monkeypatch: pytest.MonkeyPatch) -> None:
    ns = _Namespace().install(monkeypatch)
    first = await _taxonomy()
    second = await _taxonomy()
    assert first.memory_count == 5 and second.memory_count == 5
    assert [t.value for t in second.tags] == ["ops"]
    # one version read per call, one scan
    assert ns.scans == 1 and len(ns.ch.statements("max(version) FROM loom.memory")) == 2
    assert list(ns.published) == ["taxonomy.v3@41:7:0:50:50:0"]


async def test_a_new_version_or_other_arguments_recompute(monkeypatch: pytest.MonkeyPatch) -> None:
    """A join or a decision moves the map or decision version under the same memory
    version: both the memo and the published row miss. Fails when the key names the
    memory version alone, so a decision reaches no process until the next memory write."""
    ns = _Namespace().install(monkeypatch)
    await _taxonomy()
    await _taxonomy(top_n_tags=500)
    assert ns.scans == 2  # a different top-N is a different answer
    for moved in ("v", "mv", "dv"):
        ns.versions[moved] += 1
        await _taxonomy()
    assert ns.scans == 5  # the namespace, its map and its decisions each changed
    assert len(ns.published) == 5


async def test_the_memo_is_a_copy_and_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    ns = _Namespace().install(monkeypatch)
    first = await _taxonomy()
    first.tags.clear()  # a caller mutating its answer must not poison the memo
    second = await _taxonomy()
    assert [t.value for t in second.tags] == ["ops"]
    ns.published.clear()
    later = time.monotonic() + settings.namespace_taxonomy_ttl_s + 1
    monkeypatch.setattr(time, "monotonic", lambda: later)
    await _taxonomy()
    assert ns.scans == 2  # expired → recomputed


async def test_a_client_without_a_version_is_never_remembered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NoVersion:
        scans = 0

        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list:
            self.scans += "SELECT 'tag' AS kind" in sql
            return []

    ch = _NoVersion()
    monkeypatch.setattr(ns_handlers, "get_client", lambda: ch)
    await _taxonomy()
    await _taxonomy()
    assert ch.scans == 2 and len(ns_handlers._taxonomy_cache) == 0


async def test_a_cluster_is_one_entry_and_a_hidden_name_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tom` is joined to `thomas` and `todo` is no entity: one `thomas` entry with both
    counts, no `todo`. Three times the entities asked for are ranked."""
    ns = _Namespace([("todo", 9), ("tom", 3), ("thomas", 2), ("acme", 1)])
    ns.joins = {"tom": "thomas"}
    ns.hidden = {"todo"}
    ns.install(monkeypatch)
    out = await _taxonomy(top_n_entities=2)
    assert [(e.value, e.count) for e in out.entities] == [("thomas", 5), ("acme", 1)]
    [scan] = ns.ch.statements("SELECT 'tag' AS kind")
    assert scan.params["nent"] == 6


async def test_degraded_identity_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """I12: the identity read fails. The answer is served on the names as written with
    `identity_unavailable`, nothing is remembered or published, and the next call
    computes again."""
    ns = _Namespace([("tom", 3), ("thomas", 2)])
    ns.joins = {"tom": "thomas"}
    ns.down = ["entity_canonical_map"]
    ns.install(monkeypatch)
    with degradations.scoped() as notes:
        out = await _taxonomy()
    assert [(e.value, e.count) for e in out.entities] == [("tom", 3), ("thomas", 2)]
    assert [str(n) for n in notes] == ["namespace.taxonomy: identity_unavailable (RuntimeError)"]
    assert len(ns_handlers._taxonomy_cache) == 0 and ns.published == {}
    await _taxonomy()
    assert ns.scans == 2


@pytest.mark.parametrize("cut", [False, True])
async def test_graph_view_top_500(monkeypatch: pytest.MonkeyPatch, cut: bool) -> None:
    """The Graph view asks for 500 entities, so 1,500 are resolved. `to-do` is among
    them and its head `todo` is hidden and outside them: `todo` is no display name, and
    the answer is remembered and published. With `NAME_CAP` 0 the gather is cut after its
    first round and the closing read alone hides `todo`."""
    if cut:
        monkeypatch.setattr(identity_app, "NAME_CAP", 0)
    ranked = [(f"n{i:04d}", 2000 - i) for i in range(1499)] + [("to-do", 1)]
    ns = _Namespace(ranked)
    ns.joins = {"to-do": "todo"}
    ns.hidden = {"todo"}
    ns.install(monkeypatch)
    with degradations.scoped() as notes:
        out = await _taxonomy(top_n_entities=500)
    values = [e.value for e in out.entities]
    assert len(values) == 500 and "todo" not in values
    [scan] = ns.ch.statements("SELECT 'tag' AS kind")
    assert scan.params["nent"] == 1500
    assert notes == []
    assert len(ns_handlers._taxonomy_cache) == 1 and len(ns.published) == 1


async def test_hidden_community_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stored pass labelled `todo`, which a person hides since: the community is served
    with its first visible top entity as label, a community whose top entities are all
    hidden is left out, and that answer is remembered and published."""
    ns = _Namespace()
    ns.hidden = {"todo", "misc"}
    ns.communities = [
        {"community_id": 0, "label": "todo", "size": 3, "top_entities": ["todo", "api", "db"]},
        {"community_id": 1, "label": "misc", "size": 1, "top_entities": ["misc"]},
        {"community_id": 2, "label": "web", "size": 2, "top_entities": ["web", "css"]},
    ]
    ns.install(monkeypatch)
    out = await _taxonomy(top_n_communities=12)
    assert [(c.label, c.top_entities) for c in out.communities] == [
        ("api", ["api", "db"]),
        ("web", ["web", "css"]),
    ]
    assert out.communities_computed_at
    assert len(ns_handlers._taxonomy_cache) == 1 and len(ns.published) == 1


async def test_a_failed_hidden_read_serves_the_communities_unfiltered_and_keeps_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns = _Namespace()
    ns.hidden = {"todo"}
    ns.communities = [{"community_id": 0, "label": "todo", "size": 1, "top_entities": ["todo"]}]
    ns.down = ["SELECT DISTINCT name FROM loom.entity_decisions"]
    ns.install(monkeypatch)
    with degradations.scoped() as notes:
        out = await _taxonomy(top_n_communities=12)
    assert [c.label for c in out.communities] == ["todo"]
    assert [str(n) for n in notes] == ["namespace.taxonomy: identity_unavailable (RuntimeError)"]
    assert len(ns_handlers._taxonomy_cache) == 0 and ns.published == {}


async def test_the_versions_are_read_again_sequentially_inside_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision landed its identity key a moment ago: the key statement is read again
    with sequential consistency before the memo is looked up."""
    if not settings.ch_read_your_writes:
        pytest.skip("read-your-writes is off: no key is read")
    ns = _Namespace()
    ns.in_window = True
    ns.install(monkeypatch)
    await _taxonomy()
    assert ns.version_modes == [False, True]
    ns.in_window = False
    ns.versions["dv"] += 1
    await _taxonomy()
    assert ns.version_modes == [False, True, False]
