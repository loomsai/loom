"""Override callers resolve through the base virtual; diff-shaped impact
seeds by hunk-header function name (drift-proof) and keeps files past the
20th."""

from __future__ import annotations

import pytest

from server.code.app.symbol import diff, dispatch, graph
from server.settings import settings

# The scalar code repository these tests model (none is configured by default).
pytestmark = pytest.mark.usefixtures("scalar_code_repo")

DIFF = """\
diff --git a/src/Core/BaseSettings.h b/src/Core/BaseSettings.h
--- a/src/Core/BaseSettings.h
+++ b/src/Core/BaseSettings.h
@@ -707,7 +707,7 @@ void BaseSettings<TTraits>::write(WriteBuffer & out, SettingsWriteFormat format)
 x
@@ -313,8 +313,8 @@ public:
 y
diff --git a/src/Common/maskURIPassword.h b/src/Common/maskURIPassword.h
--- a/src/Common/maskURIPassword.h
+++ b/src/Common/maskURIPassword.h
@@ -152,32 +152,55 @@ inline bool maskPresignedURLParameters(std::string & url)
 z
diff --git a/src/Core/SettingsSecrets.cpp b/src/Core/SettingsSecrets.cpp
--- /dev/null
+++ b/src/Core/SettingsSecrets.cpp
@@ -0,0 +1,36 @@
+new
"""


def test_hunk_context_name_extraction() -> None:
    f = diff._hunk_context_name
    assert (
        f("void BaseSettings<TTraits>::write(WriteBuffer & out, SettingsWriteFormat format)")
        == "BaseSettings::write"
    )
    assert (
        f("inline bool maskPresignedURLParameters(std::string & url)")
        == "maskPresignedURLParameters"
    )
    assert (
        f("void CoordinationSettings::dump(WriteBufferFromOwnString & buf) const")
        == "CoordinationSettings::dump"
    )
    assert f("public:") == ""
    assert f("try") == ""
    assert f("Skip fields with unsupported types while schema inference for format BSON.") == ""
    assert f("    if (x)") == ""


def test_parse_unified_diff_full_ranges_and_names() -> None:
    ranges, names, _ = diff._parse_unified_diff_full(DIFF)
    assert ranges["src/Core/BaseSettings.h"] == [(707, 713), (313, 320)]
    assert names["src/Core/BaseSettings.h"] == {"BaseSettings::write"}
    assert names["src/Common/maskURIPassword.h"] == {"maskPresignedURLParameters"}
    assert ranges["src/Core/SettingsSecrets.cpp"] == [(1, 36)]  # new file: whole span
    assert ranges["src/Common/maskURIPassword.h"] == [(152, 206)]


def test_name_matches_is_suffix_qualified_only() -> None:
    assert diff._name_matches("DB::BaseSettings::write", "BaseSettings::write")
    assert diff._name_matches("DB::maskPresignedURLParameters", "maskPresignedURLParameters")
    assert not diff._name_matches("DB::Other::write", "BaseSettings::write")
    assert not diff._name_matches("DB::BaseSettings::write", "")


class _Repo:
    """Fake corpus shaped like the real one: signatures carry NO virtual/override
    keywords, the override's class has no inherits edge indexed, IStorage is a
    base by naming convention. Neither fact establishes an inheritance relationship."""

    SIG8 = "(QueryPlan &, const Names &, const StorageSnapshotPtr &, SelectQueryInfo &, ContextPtr, QueryProcessingStage::Enum, size_t, size_t)"

    async def symbols_by_name(self, org, ns, name, *, limit=50):
        if name == "DB::StorageReplicatedMergeTree":
            return [{"symbol_id": "cls1", "qualified_name": name, "kind": "class"}]
        if name == "DB::IStorage":
            return [{"symbol_id": "istorage", "qualified_name": name, "kind": "class"}]
        if name == "DB::IReadable":
            return [{"symbol_id": "ireadable", "qualified_name": name, "kind": "class"}]
        return []

    async def methods_named(self, org, ns, method, *, limit=300):
        assert method == "read"
        return [
            {
                "symbol_id": "ovr",
                "qualified_name": "DB::StorageReplicatedMergeTree::read",
                "kind": "function",
                "signature": self.SIG8,
            },
            {
                "symbol_id": "base1",
                "qualified_name": "DB::IStorage::read",
                "kind": "function",
                "signature": self.SIG8,
            },
            {
                "symbol_id": "other",
                "qualified_name": "DB::IReadable::read",
                "kind": "function",
                "signature": "(char *, size_t)",
            },
        ]

    async def edges_for_symbols(self, org, ns, ids, *, direction, edge_kinds=None, limit=200):
        return []  # NO inherits edges anywhere (IStorage qualifies by its interface name)


@pytest.mark.asyncio
async def test_dispatch_seeds_do_not_guess_an_unrelated_interface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    seeds = [
        {
            "symbol_id": "ovr",
            "qualified_name": "DB::StorageReplicatedMergeTree::read",
            "kind": "function",
            "signature": _Repo.SIG8,
        }
    ]
    out = await dispatch._dispatch_seeds(_Repo(), "clickhouse", "code-clickhouse", seeds)  # type: ignore[arg-type]
    assert out == []


class _ManyRepo:
    async def symbols_by_name(self, org, ns, name, *, limit=50):
        return [
            {
                "symbol_id": f"s{i}",
                "qualified_name": f"DB::Class{i}::setColumns",
                "kind": "function",
                "signature": "(x)",
                "path": f"src/{i}.cpp",
                "tier": "scip",
            }
            for i in range(12)
        ]

    async def symbols_by_ids(self, org, ns, ids):
        return []

    async def edges_for_symbols(self, *a, **k):
        raise AssertionError("must not walk the graph for an ambiguous bare name")


@pytest.mark.asyncio
async def test_callers_refuses_ambiguous_bare_name_without_walking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_symbol import CodeCallersInput

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(graph, "CodeRepo", _ManyRepo)
    out = await graph.handle_code_callers(CodeCallersInput(name="setColumns"))
    assert out.ambiguous is True and out.edges == []
    assert len(out.candidates) == 12 and "qualify" in out.note


@pytest.mark.asyncio
async def test_dispatch_skips_heuristics_when_namespace_has_override_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _has(repo, org, ns):
        return True

    monkeypatch.setattr(dispatch, "_namespace_has_override_edges", _has)
    seeds = [
        {
            "symbol_id": "ovr",
            "qualified_name": "DB::StorageReplicatedMergeTree::read",
            "kind": "function",
            "signature": _Repo.SIG8,
        }
    ]
    # No relationship from the seed is indexed.
    assert await dispatch._dispatch_seeds(_Repo(), "o", "n", seeds) == []  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_dispatch_seeds_skip_free_functions() -> None:
    seeds = [
        {"symbol_id": "f", "qualified_name": "freeFunction", "kind": "function", "signature": "()"}
    ]
    assert await dispatch._dispatch_seeds(_Repo(), "o", "n", seeds) == []  # type: ignore[arg-type]


class _HierRepo(_Repo):
    async def edges_for_symbols(self, org, ns, ids, *, direction, edge_kinds=None, limit=200):
        if direction == "callees" and ids == ["cls1"] and edge_kinds == ["inherits"]:
            return [{"to_qualified_name": "DB::MergeTreeData", "to_symbol_id": "cls2"}]
        return await super().edges_for_symbols(
            org, ns, ids, direction=direction, edge_kinds=edge_kinds, limit=limit
        )

    async def symbols_by_name(self, org, ns, name, *, limit=50):
        if name == "DB::MergeTreeData::read":
            return [
                {
                    "symbol_id": "b2",
                    "qualified_name": name,
                    "kind": "function",
                    "signature": self.SIG8,
                }
            ]
        return await super().symbols_by_name(org, ns, name, limit=limit)


@pytest.mark.asyncio
async def test_dispatch_seeds_prefer_hierarchy_when_indexed() -> None:
    seeds = [
        {
            "symbol_id": "ovr",
            "qualified_name": "DB::StorageReplicatedMergeTree::read",
            "kind": "function",
            "signature": _Repo.SIG8,
        }
    ]
    out = await dispatch._dispatch_seeds(_HierRepo(), "o", "n", seeds)  # type: ignore[arg-type]
    assert [(r["qualified_name"], r["via"]) for r in out] == [
        ("DB::MergeTreeData::read", "inherits")
    ]


class _GoHierRepo(_Repo):
    """A Go namespace whose compiler tier carries
    `overrides` edges (scip-go's standard-library relationships) but none for
    the seed; the fast tier's struct → interface edge is what reaches the
    interface method."""

    async def edges_for_symbols(self, org, ns, ids, *, direction, edge_kinds=None, limit=200):
        if direction == "callees" and ids == ["st1"] and edge_kinds == ["inherits"]:
            return [{"to_qualified_name": "lib.driver.driver::Conn", "to_symbol_id": "if1"}]
        return await super().edges_for_symbols(
            org, ns, ids, direction=direction, edge_kinds=edge_kinds, limit=limit
        )

    async def symbols_by_name(self, org, ns, name, *, limit=50):
        if name == "root.clickhouse::clickhouse":
            return [
                {
                    "symbol_id": "st1",
                    "qualified_name": name,
                    "kind": "struct",
                    "signature": "type clickhouse struct",
                }
            ]
        if name == "lib.driver.driver::Conn::Query":
            return [
                {
                    "symbol_id": "im1",
                    "qualified_name": name,
                    "kind": "method",
                    "signature": "(ctx context.Context) (Rows, error)",
                }
            ]
        return []

    async def methods_named(self, org, ns, method, *, limit=300):
        raise AssertionError("the by-name rung must stay behind the overrides gate")


@pytest.mark.asyncio
async def test_go_seed_keeps_the_hierarchy_walk_under_the_overrides_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _has(repo, org, ns):
        return True

    monkeypatch.setattr(dispatch, "_namespace_has_override_edges", _has)
    seeds = [
        {
            "symbol_id": "ovr",
            "qualified_name": "root.clickhouse::clickhouse::Query",
            "kind": "function",
            "signature": "(ctx context.Context) (rows driver.Rows, err error)",
            "path": "clickhouse.go",
        }
    ]
    out = await dispatch._dispatch_seeds(_GoHierRepo(), "o", "n", seeds)  # type: ignore[arg-type]
    assert [(r["qualified_name"], r["via"]) for r in out] == [
        ("lib.driver.driver::Conn::Query", "inherits")
    ]
    # a C++ seed under the same gate still skips every heuristic (scip-clang is complete)
    cpp = [
        {
            "symbol_id": "ovr",
            "qualified_name": "DB::StorageReplicatedMergeTree::read",
            "kind": "function",
            "signature": _Repo.SIG8,
            "path": "src/Storages/StorageReplicatedMergeTree.cpp",
        }
    ]
    assert await dispatch._dispatch_seeds(_Repo(), "o", "n", cpp) == []  # type: ignore[arg-type]


class _SwiftExtensionRepo(_Repo):
    """A Swift struct with five extensions in its file, the one that declares the
    conformance the smallest: its `inherits` edge is what reaches the protocol's
    requirement. The name read honours `limit` and sorts as the store does (the type, then
    the longest span first)."""

    async def edges_for_symbols(self, org, ns, ids, *, direction, edge_kinds=None, limit=200):
        if direction == "callees" and "ext" in ids and edge_kinds == ["inherits"]:
            return [{"to_qualified_name": "Sources.Notes.Note::Renderable", "to_symbol_id": "p"}]
        return []

    async def symbols_by_name(self, org, ns, name, *, limit=50):
        if name == "Sources.Notes.Note::Note":
            extensions = [f"ui{i}" for i in range(4)] + ["ext"]
            return [
                {"symbol_id": "st", "qualified_name": name, "kind": "struct"},
                *(
                    {"symbol_id": e, "qualified_name": name, "kind": "type_extension"}
                    for e in extensions
                ),
            ][:limit]
        if name == "Sources.Notes.Note::Renderable::display":
            return [{"symbol_id": "req", "qualified_name": name, "kind": "function"}]
        return []


@pytest.mark.asyncio
async def test_a_swift_method_reaches_its_requirement_through_the_extension() -> None:
    seeds = [
        {
            "symbol_id": "m",
            "qualified_name": "Sources.Notes.Note::Note::display",
            "kind": "function",
            "signature": "(width: Int) -> String",
            "path": "Sources/Notes/Note.swift",
        }
    ]
    out = await dispatch._dispatch_seeds(_SwiftExtensionRepo(), "o", "n", seeds)  # type: ignore[arg-type]
    assert [(r["qualified_name"], r["via"]) for r in out] == [
        ("Sources.Notes.Note::Renderable::display", "inherits")
    ]


class _SwiftEnumRepo(_Repo):
    """A Swift enum that conforms to a protocol in its own declaration."""

    async def edges_for_symbols(self, org, ns, ids, *, direction, edge_kinds=None, limit=200):
        if direction == "callees" and ids == ["en"] and edge_kinds == ["inherits"]:
            return [{"to_qualified_name": "Sources.Notes.Note::Renderable", "to_symbol_id": "p"}]
        return []

    async def symbols_by_name(self, org, ns, name, *, limit=50):
        if name == "Sources.Notes.Note::Priority":
            return [{"symbol_id": "en", "qualified_name": name, "kind": "enum"}]
        if name == "Sources.Notes.Note::Renderable::display":
            return [{"symbol_id": "req", "qualified_name": name, "kind": "function"}]
        return []


@pytest.mark.asyncio
async def test_a_swift_enum_method_reaches_its_requirement() -> None:
    seeds = [
        {
            "symbol_id": "m",
            "qualified_name": "Sources.Notes.Note::Priority::display",
            "kind": "function",
            "signature": "(width: Int) -> String",
            "path": "Sources/Notes/Note.swift",
        }
    ]
    out = await dispatch._dispatch_seeds(_SwiftEnumRepo(), "o", "n", seeds)  # type: ignore[arg-type]
    assert [(r["qualified_name"], r["via"]) for r in out] == [
        ("Sources.Notes.Note::Renderable::display", "inherits")
    ]


@pytest.mark.asyncio
async def test_a_swift_extension_seed_folds_the_members_it_adds() -> None:
    ext = "Sources.Note+Renderable::Note"
    member = {"symbol_id": "d", "qualified_name": f"{ext}::display", "kind": "function"}

    class _Members:
        def __init__(self) -> None:
            self.asked: list[list[str]] = []

        async def members_of(self, org, ns, qualified_names, limit=64):
            self.asked.append(list(qualified_names))
            return [member]

    repo = _Members()
    seeds = [{"symbol_id": "x", "kind": "type_extension", "qualified_name": ext}]
    assert await dispatch._member_seeds(repo, "o", "n", seeds) == [member]  # type: ignore[arg-type]
    assert repo.asked == [[ext]]


def test_partial_relationship_languages() -> None:
    assert dispatch._partial_relationships("clickhouse.go")
    assert dispatch._partial_relationships("web/src/Grid.tsx")
    assert dispatch._partial_relationships("server/memory/app/x.py")
    assert dispatch._partial_relationships("Sources/Notes/Store.swift")  # no compiler tier
    assert dispatch._partial_relationships("app/Models/Order.php")  # no compiler tier
    assert not dispatch._partial_relationships("src/Core/Field.cpp")
    assert not dispatch._partial_relationships("")


def test_touched_rows_carry_a_definitions_tier_ids_and_rank_changed_lines_first() -> None:
    def row(sid: str, name: str, path: str, start: int, end: int, **more: object) -> dict:
        return {
            "symbol_id": sid,
            "qualified_name": name,
            "path": path,
            "start_line": start,
            "end_line": end,
            "tier": "scip",
            **more,
        }

    rows = [
        # one definition both tiers hold, as the store folds it: the compiler row carrying
        # the parser row's extent and id
        row("sc_f", "DB::f", "src/a.cpp", 10, 20, tier_ids=["sc_f", "ts_f"]),
        row("sc_g", "DB::g", "src/a.cpp", 30, 40),  # a hunk inside g
        row("sc_h", "DB::h", "src/a.cpp", 90, 90),  # one line: only a header can name it
        row("sc_i", "DB::i", "src/a.cpp", 50, 60),  # only headers name it
        row("get", "DB::C::x", "src/a.cpp", 100, 104),  # two definitions under one name
        row("set", "DB::C::x", "src/a.cpp", 106, 110),
        row("sc_k", "DB::k", "src/b.cpp", 1, 5),  # files-only: every function
    ]
    hunks = [
        diff.Hunk("i", ((35, 36),), ()),  # its lines sit in g, whatever the header says
        diff.Hunk("", ((15, 15),), ()),  # inside f
        diff.Hunk("h", ((95, 95),), ()),  # in no definition; h has no body extent
        diff.Hunk("i", ((70, 70),), ()),  # in no definition; i's body ends above it
        diff.Hunk("x", ((108, 108),), ()),  # in the second x only
    ]
    touched, seed_ids, unmapped = diff._touched_rows_for_diff(rows, {"src/a.cpp": hunks})
    assert [(r["symbol_id"], r["via"]) for r in touched] == [
        ("sc_f", "hunk"),
        ("sc_g", "hunk"),
        ("set", "hunk"),
        ("sc_h", "header"),
        ("sc_k", "file"),
    ]
    assert touched[0]["tier_ids"] == ["sc_f", "ts_f"]
    assert seed_ids == ["sc_f", "ts_f", "sc_g", "set", "sc_h", "sc_k"]
    assert unmapped == 1
