"""Legal holds as values: labels, targets, the held set, rows of an unknown state or kind,
the confirm hash and the SQL fragments' shape."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from server.code.domain.index.repo_documents import address, repo_id
from server.core.errors import ValidationError
from server.knowledge.domain import legal_holds as d
from server.knowledge.domain.legal_holds import (
    EMPTY,
    HeldSet,
    Hold,
    HoldsUnreadable,
    Target,
    held_set_in,
    held_set_of,
    hold_from_row,
    hold_label,
    normalized_targets,
    parse_hold_label,
    placer_name,
    repository_record_name,
    source_names_of,
    unreadable_message,
    would_run_sha256,
)
from server.observability.event_args import bounded_error

T = datetime(2026, 12, 3, 9, 30)
REMOTE = "https://git.example/acme/handbook.git"
RID = repo_id(REMOTE, "acme/handbook")
MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


def _row(**kw: object) -> dict[str, object]:
    row: dict[str, object] = {
        "org": "acme",
        "namespace": "legal",
        "hold_no": 7,
        "state": "active",
        "reason": "Matter 2026-14",
        "targets": [("source", "a", "id-a"), ("document", "docs://x", "")],
        "placed_by": "human:ana@acme.com",
        "placed_at": T,
        "updated_by": "human:ana@acme.com",
        "updated_at": T,
        "released_by": "",
        "released_at": None,
        "erased_at": None,
        "version": 3,
    }
    row.update(kw)
    return row


def _hold(no: int, *targets: tuple[str, str], state: str = "active") -> Hold:
    return hold_from_row(_row(hold_no=no, state=state, targets=[(k, v, "") for k, v in targets]))


def test_labels_round_trip() -> None:
    assert hold_label(7) == "H-7"
    assert parse_hold_label("H-7") == parse_hold_label(" h-7 ") == 7
    assert parse_hold_label("H-1") == 1
    assert parse_hold_label("H-999999999") == 999_999_999  # nine digits
    for bad in ("H-0", "H-07", "7", "H-", "H-1234567890", "X-7"):
        with pytest.raises(ValueError) as e:
            parse_hold_label(bad)
        assert str(e.value) == (
            "a legal hold id is H-<number>, where the number is at least 1, has no leading "
            "zero and has at most nine digits"
        )


def test_a_row_reads_as_a_hold() -> None:
    hold = hold_from_row(_row())
    assert hold.label == "H-7"
    assert hold.targets == (Target("source", "a", "id-a"), Target("document", "docs://x", ""))


def test_a_row_this_build_cannot_read_is_unreadable_never_no_hold() -> None:
    with pytest.raises(HoldsUnreadable):
        hold_from_row(_row(state="suspended"))
    with pytest.raises(HoldsUnreadable):
        hold_from_row(_row(targets=[("channel", "x", "")]))


def test_targets_are_normalized_and_deduplicated() -> None:
    got = normalized_targets(
        [("source", " Weekly-Planning"), ("source", "weekly-planning"), ("document", " docs://x ")]
    )
    assert [t.key() for t in got] == ["source:weekly-planning", "document:docs://x"]
    with pytest.raises(ValidationError):
        normalized_targets([("channel", "x")])
    with pytest.raises(ValidationError):
        normalized_targets([("document", "  ")])


def test_the_held_set_covers_by_any_source_tag_or_address() -> None:
    held = held_set_of([_hold(7, ("source", "a")), _hold(9, ("source", "a"), ("document", "u"))])
    assert held.covers({"b", "a"}, "v") == (7, 9)
    assert held.covers("a", "v") == (7, 9)
    assert held.covers(None, "u") == (9,)
    assert held.covers({"b"}, "v") == ()
    assert held.has_sources() and not held.empty()
    assert held.source_tags() == ["source:a"]
    assert HeldSet({}, {}).empty()


def test_a_repository_target_covers_its_document_set_by_address() -> None:
    held = held_set_of([_hold(4, ("repository", RID)), _hold(6, ("document", "u"))])
    assert held.covers(None, address(RID, "docs/a.md")) == (4,)
    # a source's document linking the repository carries its tag, never its address
    assert held.covers({"repo:" + RID}, f"https://git.example/acme/{RID}") == ()
    assert held.covers(None, address("0123456789", "docs/a.md")) == ()
    assert held.covers(None, address(RID, "docs/a:b.md")) == (4,)
    assert held.covers(None, "docs://x") == () and held.covers(None, "repo-doc") == ()
    assert not held.empty() and not HeldSet({}, {}, {RID: (4,)}).empty()
    assert held.repo_prefixes() == [f"repo-doc:{RID}:"] and EMPTY.repo_prefixes() == []
    assert repository_record_name(RID) == f"repo:{RID}"


def test_a_mirrors_held_set_keeps_the_source_targets_alone() -> None:
    holds = [_hold(4, ("source", "a"), ("document", "u"), ("repository", RID))]
    mirror = held_set_in("acl-" + "a1" * 12, holds)
    assert mirror.sources == {"a": (4,)} and not mirror.docs and not mirror.repos
    assert held_set_in("team", holds) == held_set_of(holds)
    assert held_set_of(holds).repos == {RID: (4,)}


def test_a_repository_is_named_by_its_tag_its_id_or_its_remote() -> None:
    got = normalized_targets(
        [("repository", f"repo:{RID}"), ("repository", RID), ("repository", f" {REMOTE} ")]
    )
    assert [t.key() for t in got] == [f"repository:{RID}"]
    # A path on the machine names no repository: its folders are no host, owner or name.
    for bad in ("repo:xyz", "not a repository", "  ", "/srv/git/acme/api.git"):
        with pytest.raises(ValidationError):
            normalized_targets([("repository", bad)])


def _refusal(named: str) -> str:
    """The whole text a repository target that names no repository is refused with."""
    return (
        f"target repository: {named} names no repository; "
        "name one by its remote (host/owner/name) or its repo:<id> tag"
    )


@pytest.mark.parametrize(
    ("value", "named"),
    [
        ("https://ci:made-up@git.example/api.git", "'git.example/api'"),
        ("ssh://ci:made-up@git.example:2222/api.git", "'git.example/api'"),
        ("ci@git.example:api.git", "'git.example/api'"),
        ("ci:made-up@git.example:api.git", "'git.example/api'"),
        ("https://git.example/api.git?token=made-up", "the value sent"),
        ("https://git.example/api.git#made-up", "the value sent"),
        ("ci@made-up@git.example:api.git", "'git.example/api'"),
        ("ci:made/up@git.example/api", "the value sent"),
    ],
)
def test_a_refused_repository_target_reads_its_quoted_name_or_fixed_words_and_the_remedy(
    value: str, named: str
) -> None:
    """Fails when the refusal of a remote that names no repository is any text but the
    reference without its user info between quotes, its host part read after its last
    `@`, or the fixed words for a value with a query, a fragment or an `@` its reduction
    keeps, followed by the remedy."""
    with pytest.raises(ValidationError) as e:
        normalized_targets([("repository", value)])
    assert e.value.message == _refusal(named)


def test_a_refused_repository_target_with_no_scheme_or_login_is_named_as_typed() -> None:
    """Fails when the refusal of a value with no scheme and no `@` leaves the value out: a
    caller that sends several targets reads there which one was refused."""
    with pytest.raises(ValidationError) as e:
        normalized_targets([("repository", "not a repository")])
    assert "'not a repository'" in e.value.message


@pytest.mark.parametrize(
    "value",
    [
        "/srv/git/acme/api.git",
        "file:///srv/git/acme/api.git",
        "C:/Users/ci/acme/api",
        "C:\\Users\\ci\\acme\\api",
        "~/git/acme/api",
        "ci@/srv/git/acme/api.git",
        "git.example/acme/api\\1234",
    ],
)
def test_a_refused_repository_target_that_is_a_path_on_the_machine_is_named_by_no_folder(
    value: str,
) -> None:
    """Fails when the refusal of a repository target that is a path on the machine (plain,
    a `file` URL, one with a drive letter, one under `~/` or one after a login) or whose
    reduction holds a `\\` is any text but the fixed words and the remedy, in the answer
    or in its bounded first line: it then holds a folder of the value."""
    with pytest.raises(ValidationError) as e:
        normalized_targets([("repository", value)])
    assert e.value.message == _refusal("the value sent")
    assert bounded_error(e.value) == ("ValidationError", _refusal("the value sent"))
    assert not any(
        part in e.value.message for part in ("srv", "git", "acme", "api", "Users", "1234")
    )


@pytest.mark.parametrize(
    "value",
    [
        "ssh://ci:made-up%40git.example/acme/api.git",
        "ci%40git.example:acme/api.git",
        "git.example/acme/api%3Fmade-up",
        "https://git.example/acme/api%23made-up",
        "acme/api%40team",
        # the escape stands in a user info the reader cuts
        "https://ci%40corp:made-up@git.example/api.git",
    ],
)
def test_a_refused_repository_target_with_a_percent_encoded_character_is_named_by_the_fixed_words(
    value: str,
) -> None:
    """Fails when a repository target that holds a percent-encoded `@`, `?` or `#` names
    a repository, or when its refusal is any text but the fixed words and the remedy, in
    the answer or in its bounded first line: it then holds a part of the value."""
    with pytest.raises(ValidationError) as e:
        normalized_targets([("repository", value)])
    assert e.value.message == _refusal("the value sent")
    assert bounded_error(e.value) == ("ValidationError", _refusal("the value sent"))


def test_a_repository_target_whose_escape_stands_in_a_cut_user_info_names_its_repository() -> None:
    """Fails when an escape inside a user info the reader cuts costs a repository target
    its id: the remote names the repository of the URL without that user info."""
    (target,) = normalized_targets(
        [("repository", "https://ci%40corp:made-up@git.example/acme/api.git")]
    )
    assert target == normalized_targets([("repository", "https://git.example/acme/api.git")])[0]


@pytest.mark.parametrize(
    ("value", "named"),
    [
        pytest.param("acme/api", "'acme/api'", id="two-parts"),
        pytest.param("acme/a\u200bpi", "'acme/a\\u200bpi'", id="zero-width-character"),
        pytest.param("acme/" + "api" * 681, "(name not shown)", id="2048-characters"),
    ],
)
def test_the_bounded_first_line_of_a_repository_targets_refusal_holds_no_part_of_the_name(
    value: str, named: str
) -> None:
    """Fails when the refusal names a value outside quotes, with a character that renders
    as nothing, or past the bound on a listed name: the bounded first line of the error
    then holds a part of the name."""
    with pytest.raises(ValidationError) as e:
        normalized_targets([("repository", value)])
    assert e.value.message == _refusal(named)
    kept = "'…'" if named.startswith("'") else named
    assert bounded_error(e.value) == ("ValidationError", _refusal(kept))


def test_the_targets_gate_names_its_migration_file() -> None:
    (path,) = MIGRATIONS.glob(f"{d.HOLD_TARGETS_MIGRATION:03d}_*.sql")
    assert path.name == f"{d.HOLD_TARGETS_MIGRATION:03d}_legal_hold_targets.sql"
    body = [ln for ln in path.read_text().splitlines() if ln.strip() and not ln.startswith("--")]
    assert body == []  # a gate: it changes no table


def test_a_build_that_knows_two_kinds_reads_a_repository_hold_as_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The previous build's reader: a hold it cannot read keeps everything."""
    monkeypatch.setattr(d, "TARGET_KINDS", ("source", "document"))
    with pytest.raises(HoldsUnreadable):
        hold_from_row(_row(targets=[("repository", RID, "")]))


def test_a_released_hold_holds_nothing() -> None:
    with pytest.raises(ValueError):
        held_set_of([_hold(7, ("source", "a"), state="released")])


def test_source_names_and_placer() -> None:
    assert source_names_of(["source:a", "team", "source:b"]) == {"a", "b"}
    assert placer_name("human:ana@acme.com") == "ana@acme.com"


def test_the_hash_changes_with_what_runs_and_what_is_let_go() -> None:
    def h(
        label: str = "H-7", keys: tuple[str, ...] = ("k1",), counts: dict[str, int] | None = None
    ) -> str:
        return would_run_sha256(
            label,
            list(keys),
            groups=(),
            counts=counts if counts is not None else {"retention": 3},
            erasures=[],
            still_held=[],
            truncated=False,
        )

    base = h()
    assert len(base) == 64 and base == h(keys=("k1",))
    assert base != h(label="H-8")
    assert base != h(keys=("k2",))
    assert base != h(counts={"retention": 4})
    assert h(keys=("a", "b")) == h(keys=("b", "a"))


def test_unreadable_messages_name_what_did_not_happen() -> None:
    assert "nothing was deleted" in unreadable_message("delete")
    assert "nothing was moved" in unreadable_message("move")
    with pytest.raises(KeyError):
        unreadable_message("archive")


def test_the_sql_reads_the_head_and_fails_on_an_unknown_kind() -> None:
    assert "loom.documents FINAL" in d.HELD_DOCUMENTS_SQL
    # Both the namespace's own targets and those projected onto its mirror fail on a
    # kind this build does not know: an unread hold never reads as none in the mirror.
    assert (
        d.HELD_TARGETS_SQL.count("throwIf(t.kind NOT IN ('source', 'document', 'repository')") == 2
    )
    assert "{held_ns:Array(String)}" in d.HELD_DOCUMENTS_SQL
    for fragment in (d.HELD_DOCUMENTS_SQL, d.released_sql(), d.covered_sql()):
        assert "ALTER" not in fragment and "DELETE" not in fragment
