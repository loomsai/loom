"""The person listing recorder: every committed set replays to its verdict, the walk reads
what the server's client reads and never turns a transient or a missing recording into a
refusal, a run is checked before its first request, and a raw tree is neutralized with
one map or not written at all.

Each synthetic set is the neutralized recording of a workspace `page_store.SYNTHETIC_SETS`
builds. `LOOM_UPDATE_PERSON_LISTING_SETS=1 python -m pytest
source_worker/tests/test_record_person_listing.py` records them again; run `make format`
and read the diff before committing it.
"""

from __future__ import annotations

import itertools
import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import record_person_listing as rpl
from page_store import (
    SYNTHETIC_SETS,
    PageStore,
    block,
    ground_truth,
    object_id,
    page,
    paragraph,
    relation,
    rich_text,
    workspace,
)

SETS = Path(__file__).parent / "fixtures" / "person_listing" / "notion"
E0 = {"a": "token-a-e0", "b": "token-b-e0"}
E1 = {"a": "token-a-e1"}
_KEEP = object()
_UPDATE = os.environ.get("LOOM_UPDATE_PERSON_LISTING_SETS") == "1"


def _record(
    store: PageStore,
    tmp: Path,
    epoch: str,
    persons: dict[str, str],
    *,
    truth: Any = _KEEP,
    raw: Path | None = None,
    sleeps: list[float] | None = None,
) -> int:
    """Run `record` against the store. Before the revocation the store's own ground truth
    is passed unless `truth` says otherwise (None passes none)."""
    argv = ["record", "--kind", "notion", "--epoch", epoch, "--raw-out", str(raw or tmp / "raw")]
    for name, token in persons.items():
        (tmp / token).write_text(token + "\n", encoding="utf-8")
        argv += ["--person", f"{name}={tmp / token}"]
    if truth is _KEEP:
        truth = ground_truth(store) if epoch == "e0" else None
    if truth is not None:
        (tmp / "truth.json").write_text(json.dumps(truth), encoding="utf-8")
        argv += ["--ground-truth", str(tmp / "truth.json")]
    sleep = (sleeps if sleeps is not None else []).append
    return rpl.main(argv, transport=store.transport(), sleep=sleep)


def _recorded(store: PageStore, tmp: Path) -> Path:
    assert _record(store, tmp, "e0", E0) == 0
    assert _record(store, tmp, "e1", E1) == 0
    return tmp / "raw"


def _files(directory: Path) -> dict[str, str]:
    return {
        path.relative_to(directory).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(directory.rglob("*.json"))
    }


def _loaded(directory: Path) -> dict[str, Any]:
    return {name: json.loads(text) for name, text in _files(directory).items()}


def _values(tree: Any, key: str) -> Iterator[Any]:
    """Every value held under `key` anywhere in a JSON tree."""
    if isinstance(tree, dict):
        for name, value in tree.items():
            if name == key:
                yield value
            yield from _values(value, key)
    elif isinstance(tree, list):
        for value in tree:
            yield from _values(value, key)


# Committed sets


@pytest.mark.parametrize(
    "directory", sorted(p for p in SETS.iterdir() if p.is_dir()), ids=lambda p: p.name
)
def test_every_committed_set_replays_to_its_verdict(
    directory: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    expected = json.loads((directory / "verdict.json").read_text(encoding="utf-8"))
    code = rpl.main(["judge", str(directory), "--json"])
    assert json.loads(capsys.readouterr().out) == expected
    assert code == (0 if expected["outcome"] == "proven" else 1)


@pytest.mark.parametrize("name", sorted(SYNTHETIC_SETS))
def test_each_synthetic_set_is_the_recording_of_its_workspace(name: str, tmp_path: Path) -> None:
    built = tmp_path / "set"
    raw = _recorded(SYNTHETIC_SETS[name](), tmp_path)
    assert rpl.main(["neutralize", str(raw), "--out", str(built)]) == 0
    if _UPDATE:
        shutil.rmtree(SETS / name, ignore_errors=True)
        shutil.copytree(built, SETS / name)
        rpl.main(["judge", str(SETS / name), "--write"])
    committed = _loaded(SETS / name)
    del committed["verdict.json"]  # judge's, which the replay above checks
    assert _loaded(built) == committed, (
        f"{name} differs; LOOM_UPDATE_PERSON_LISTING_SETS=1 records it again"
    )


def test_the_synthetic_sets_seed_every_outcome() -> None:
    verdicts = {
        name: json.loads((SETS / name / "verdict.json").read_text(encoding="utf-8"))
        for name in SYNTHETIC_SETS
    }
    reasons = {name: f"{v['probe']}:{v['rule']}" for name, v in verdicts.items()}
    assert reasons == {
        "meets": "None:None",
        "composed": "None:None",
        "exposed": "soundness:listed_exposed",
        "denied": "soundness:listed_denied",
        "revoked_listed": "revocation:revoked_listed",
        "revoked_opened": "revocation:revoked_opened",
        "differs": "content_invariance:content_differs",
    }
    # Search is not an inventory, so no walk of this kind is complete.
    assert not any(v["enumeration_complete"] for v in verdicts.values())


def test_the_judge_prints_paths_where_content_differs_never_values(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert rpl.main(["judge", str(SETS / "differs")]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "person_listing notion failed content_invariance:content_differs",
        "enumeration complete: no",
        "persons: a 3 listed, b 2 listed",
        "differs at $.properties.Related.relation[0]",
    ]


def test_an_unrecorded_request_stops_the_judgement_and_never_reads_as_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = shutil.copytree(SETS / "meets", tmp_path / "meets")
    opens = [
        path
        for path in sorted((copy / "persons" / "a" / "e1").iterdir())
        if json.loads(path.read_text())["request"]["path"].startswith("/v1/pages/")
    ]
    opens[0].unlink()  # a 404 here would read as `refused`, and the set as proven
    assert rpl.main(["judge", str(copy)]) == 2
    assert "no recorded exchange answers GET /v1/pages/" in capsys.readouterr().err


# The walk


def test_a_recorded_workspace_replays_to_the_same_verdict_before_and_after_neutralizing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = _recorded(workspace(page_size=1), tmp_path)
    capsys.readouterr()
    assert rpl.main(["judge", str(raw), "--json"]) == 0
    before = capsys.readouterr().out
    assert rpl.main(["neutralize", str(raw), "--out", str(tmp_path / "set")]) == 0
    assert rpl.main(["judge", str(tmp_path / "set"), "--json"]) == 0
    assert capsys.readouterr().out == before
    # One result a page: the listings followed their cursors.
    sent = [json.loads(t)["request"] for k, t in _files(raw).items() if k.startswith("persons/")]
    assert any(r["path"] == "/v1/search" and "start_cursor" in r["body"] for r in sent)


def test_requests_go_one_at_a_time_at_the_documented_pace(tmp_path: Path) -> None:
    store, sleeps = workspace(), []
    assert _record(store, tmp_path, "e0", E0, sleeps=sleeps) == 0
    assert set(sleeps) == {rpl.PACE_S}
    assert len(sleeps) == len(store.requests) - 1  # one pause between two requests


def test_a_refused_child_database_is_recorded_and_skipped_and_its_page_still_walked() -> None:
    store = workspace()
    holder, hidden, child = object_id("a_only"), object_id("hidden"), object_id("a_child")
    store.add(page(child, "A Child"))
    store.put(
        holder,
        block(hidden, "child_database", {"title": "Hidden"}),
        block(child, "child_page", {"title": "A Child"}, children=True),
    )
    store.views["token-a-e0"].opens.add(child)
    kept: list[dict[str, Any]] = []
    with rpl.api_client(store.transport(), "token-a-e0") as client:
        listed = rpl.walk(rpl.Upstream(client, keep=kept.append))
    assert child in listed
    answers = {e["request"]["path"]: e["response"]["status"] for e in kept}
    assert answers[f"/v1/databases/{hidden}"] == 404
    assert answers[f"/v1/blocks/{child}/children"] == 200


def test_a_child_page_counts_as_listed_only_once_its_own_read_answers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The shared page names a child page only a opens: b reads the block, never the page,
    # so listing it from the block alone would fail soundness with `listed_denied`.
    store = workspace()
    shared, child = object_id("shared"), object_id("a_child")
    store.add(page(child, "A Child"))
    store.put(shared, block(child, "child_page", {"title": "A Child"}))
    for token in ("token-a-e0", "token-a-e1"):
        store.views[token].opens.add(child)
    store.sharing["a"].add(child)
    raw = _recorded(store, tmp_path)
    capsys.readouterr()
    assert rpl.main(["judge", str(raw)]) == 0
    assert "persons: a 4 listed, b 2 listed" in capsys.readouterr().out.splitlines()
    b_opens = [
        json.loads(text)["response"]["status"]
        for text in _files(raw / "persons" / "b" / "e0").values()
        if f'"/v1/pages/{child}"' in text
    ]
    assert b_opens == [404]


def test_a_page_in_the_trash_is_never_listed() -> None:
    # The server's sync reads a page in the trash as absent, whether search, a data
    # source's query or another page's blocks name it.
    store = workspace()
    trashed = {name: object_id(f"trashed/{name}") for name in ("searched", "row", "child")}
    source = object_id("tasks/source")
    for key in trashed.values():
        store.add(page(key, "Trashed") | {"in_trash": True})
    store.database(object_id("tasks"), source, trashed["row"])
    store.put(object_id("shared"), block(trashed["child"], "child_page", {"title": "Trashed"}))
    view = store.views["token-a-e0"]
    view.opens |= {source, *trashed.values()}
    view.search += [trashed["searched"], source]
    with rpl.api_client(store.transport(), "token-a-e0") as client:
        listed = rpl.walk(rpl.Upstream(client))
    assert listed == {object_id(name) for name in ("a_only", "shared", "revoked")}
    read = {r.url.path for r in store.requests}
    assert {f"/v1/data_sources/{source}/query", f"/v1/pages/{trashed['child']}"} <= read
    assert not any(f"/v1/blocks/{key}/children" in read for key in trashed.values())


def test_a_refused_later_page_of_a_listing_stops_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Its first page listed a page; reading the refusal as an empty listing would drop it.
    store = workspace(page_size=1)
    database, source = object_id("tasks"), object_id("tasks/source")
    store.database(database, source, object_id("a_only"), object_id("shared"))
    store.views["token-a-e0"].opens |= {database, source}
    store.views["token-a-e0"].search.append(source)
    query = f"/v1/data_sources/{source}/query"
    store.faults[("POST", query)] = [200, 404]
    assert _record(store, tmp_path, "e0", E0) == 2
    assert f"POST {query} answered 404 after its first page" in capsys.readouterr().err


def test_a_cursor_already_followed_stops_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A repeated GET is answered from the first answer without a request, so following the
    # same cursor again would never end: a bound on the asks fails a regression at once.
    ask, asked = rpl.Upstream.ask, itertools.count()

    def bounded(up: rpl.Upstream, *args: Any, **kwargs: Any) -> tuple[int, Any]:
        if next(asked) == 100:
            raise AssertionError("the listing never ended")
        return ask(up, *args, **kwargs)

    monkeypatch.setattr(rpl.Upstream, "ask", bounded)
    store, shared = workspace(page_size=1), object_id("shared")
    second = object_id("shared/second")
    store.put(shared, paragraph(object_id("shared/first"), "First."), paragraph(second, "Second."))
    path = f"/v1/blocks/{shared}/children"
    store.stuck.add(path)
    assert _record(store, tmp_path, "e0", E0) == 2
    assert f"GET {path} answered a cursor it already followed" in capsys.readouterr().err
    cursors = [r.url.params.get("start_cursor") for r in store.requests if r.url.path == path]
    assert cursors == [None, second]


def test_a_synced_original_only_one_person_reads_makes_the_content_differ() -> None:
    store = workspace()
    shared, original = object_id("shared"), object_id("a_only/original")
    unsynced = block(original, "synced_block", {"synced_from": None}, children=True)
    store.put(object_id("a_only"), unsynced)
    store.put(original, paragraph(object_id("a_only/original/text"), "Kept in step."))
    synced = {"synced_from": {"type": "block_id", "block_id": original}}
    store.put(shared, block(object_id("shared/copy"), "synced_block", synced, children=True))
    contents = []
    for token in E0.values():
        with rpl.api_client(store.transport(), token) as client:
            contents.append(rpl.fetch(rpl.Upstream(client), shared))
    a, b = contents
    assert a["blocks"][0]["children"][0]["id"] == object_id("a_only/original/text")
    assert b["blocks"][0]["unreadable"] is True
    assert rpl.content_digest(a) != rpl.content_digest(b)


def test_a_block_is_never_read_inside_itself() -> None:
    store = workspace()
    shared, original = object_id("shared"), object_id("shared/original")
    store.put(shared, block(original, "synced_block", {"synced_from": None}, children=True))
    loop = {"synced_from": {"type": "block_id", "block_id": original}}
    store.put(original, block(object_id("shared/loop"), "synced_block", loop, children=True))
    with rpl.api_client(store.transport(), "token-a-e0") as client:
        blocks = rpl.children(rpl.Upstream(client), shared)
    assert blocks is not None
    assert "children" not in blocks[0]["children"][0]


def test_the_digest_counts_a_cut_relation_and_never_a_listings_cursor() -> None:
    cut = {"properties": {"Related": relation(object_id("a_only")) | {"has_more": True}}}
    whole = {"properties": {"Related": relation(object_id("a_only"))}}
    assert rpl.content_digest(cut) != rpl.content_digest(whole)
    # Listed one block a page, the same blocks come with a cursor and other request ids.
    digests = set()
    for page_size in (1, 100):
        store, shared = workspace(page_size), object_id("shared")
        store.put(
            shared,
            paragraph(object_id("shared/first"), "First."),
            paragraph(object_id("shared/second"), "Second."),
        )
        with rpl.api_client(store.transport(), "token-a-e0") as client:
            digests.add(rpl.content_digest(rpl.fetch(rpl.Upstream(client), shared)))
    assert len(digests) == 1


@pytest.mark.parametrize(
    ("epoch", "method", "name"),
    [("e1", "GET", "/v1/pages/{revoked}"), ("e0", "POST", "/v1/search")],
)
def test_a_transient_answer_is_retried_then_stops_naming_its_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], epoch: str, method: str, name: str
) -> None:
    store = workspace()
    path = name.format(revoked=object_id("revoked"))
    if epoch == "e1":
        assert _record(store, tmp_path, "e0", E0) == 0
    store.faults[(method, path)] = [503] * (rpl.RETRIES + 1)
    assert _record(store, tmp_path, epoch, E1 if epoch == "e1" else E0) == 2
    assert f"{method} {path} answered 503 {rpl.RETRIES + 1} times" in capsys.readouterr().err
    sent = [r for r in store.requests if (r.method, r.url.path) == (method, path)]
    assert len(sent) == rpl.RETRIES + 1


@pytest.mark.parametrize(
    ("error", "named"),
    [(httpx.ReadTimeout, "a timeout"), (httpx.RemoteProtocolError, "a connection error")],
)
def test_a_transport_error_is_retried_then_stops(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    error: type[httpx.TransportError],
    named: str,
) -> None:
    store = workspace()
    store.faults[("POST", "/v1/search")] = [error("scripted") for _ in range(rpl.RETRIES + 1)]
    assert _record(store, tmp_path, "e0", E0) == 2
    assert f"POST /v1/search answered {named} {rpl.RETRIES + 1} times" in capsys.readouterr().err
    assert len(store.requests) == rpl.RETRIES + 1


def test_a_transient_answer_then_an_answer_records_only_the_answer(tmp_path: Path) -> None:
    store = workspace()
    path = f"/v1/pages/{object_id('revoked')}"
    assert _record(store, tmp_path, "e0", E0) == 0
    store.faults[("GET", path)] = [429, httpx.ReadTimeout("scripted"), 503]
    assert _record(store, tmp_path, "e1", E1) == 0
    recorded = [
        json.loads(text)
        for text in _files(tmp_path / "raw" / "persons" / "a" / "e1").values()
        if f'"{path}"' in text
    ]
    assert [exchange["response"]["status"] for exchange in recorded] == [404]


def test_the_request_cap_stops_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = workspace()
    monkeypatch.setattr(rpl, "REQUESTS_MAX", 3)
    assert _record(store, tmp_path, "e0", E0) == 2
    assert "use a smaller test workspace" in capsys.readouterr().err
    assert len(store.requests) == 3


def test_no_token_reaches_an_output_or_a_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = workspace()
    raw = _recorded(store, tmp_path)
    assert {r.headers["Authorization"] for r in store.requests} == {
        f"Bearer {token}" for token in (*E0.values(), *E1.values())
    }
    captured = capsys.readouterr()
    written = "".join(_files(raw).values())
    for token in (*E0.values(), *E1.values()):
        assert token not in captured.out + captured.err + written


def test_progress_reaches_standard_error_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _record(workspace(), tmp_path, "e0", E0) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "a e0: 1 requests" in captured.err.splitlines()
    assert "b e0: 1 requests" in captured.err.splitlines()


# Checks before the first request


def _broken(**changes: Any) -> dict[str, Any]:
    return ground_truth(workspace()) | changes


def _undashed() -> dict[str, Any]:
    """A consistent ground truth that writes one id without its dashes."""
    truth = ground_truth(workspace())
    a_only = object_id("a_only")
    truth["opens"]["a"] = [i.replace("-", "") if i == a_only else i for i in truth["opens"]["a"]]
    return truth


@pytest.mark.parametrize(
    ("persons", "truth", "held", "message"),
    [
        (E0, None, False, "--epoch e0 needs --ground-truth"),
        (
            E0,
            _broken(exposed={"item": object_id("exposed"), "by": "b", "denied": "b"}),
            False,
            "refused by the rule exposed_by",
        ),
        (E0, _broken(opens=[]), False, "refused by the rule shape"),
        (E0 | {"c": "token-c-e0"}, _KEEP, False, "unknown: c"),
        ({"a": "token-a-e0"}, _KEEP, False, "missing: b"),
        (E0, _undashed(), False, "not an id in the store's dashed form"),
        (E0, _KEEP, True, "already holds ground_truth.json"),
    ],
)
def test_an_e0_run_is_refused_before_its_first_request(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    persons: dict[str, str],
    truth: Any,
    held: bool,
    message: str,
) -> None:
    store = workspace()
    store.views["token-c-e0"] = store.views["token-a-e0"]
    if held:
        (tmp_path / "raw").mkdir()
        (tmp_path / "raw" / "ground_truth.json").write_text("{}", encoding="utf-8")
    assert _record(store, tmp_path, "e0", persons, truth=truth) == 2
    assert message in capsys.readouterr().err
    assert store.requests == []


@pytest.mark.parametrize(
    ("persons", "truth", "held", "message"),
    [
        (E1, ground_truth(workspace()), True, "drop --ground-truth"),
        (E1, None, False, "run --epoch e0 into this directory first"),
        ({"b": "token-b-e0"}, None, True, "takes one --person, the revoked person a"),
    ],
)
def test_an_e1_run_is_refused_before_its_first_request(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    persons: dict[str, str],
    truth: Any,
    held: bool,
    message: str,
) -> None:
    store = workspace()
    if held:
        (tmp_path / "raw").mkdir()
        (tmp_path / "raw" / "ground_truth.json").write_text(
            json.dumps(ground_truth(store)), encoding="utf-8"
        )
    assert _record(store, tmp_path, "e1", persons, truth=truth) == 2
    assert message in capsys.readouterr().err
    assert store.requests == []


def test_a_stopped_epoch_is_recorded_again_once_its_directory_is_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = workspace()
    assert _record(store, tmp_path, "e0", E0) == 0
    store.faults[("GET", f"/v1/pages/{object_id('revoked')}")] = [503] * (rpl.RETRIES + 1)
    assert _record(store, tmp_path, "e1", E1) == 2
    sent = len(store.requests)
    assert _record(store, tmp_path, "e1", E1) == 2
    partial = tmp_path / "raw" / "persons" / "a" / "e1"
    assert f"remove {partial} to record e1 again" in capsys.readouterr().err
    assert len(store.requests) == sent
    shutil.rmtree(partial)
    assert _record(store, tmp_path, "e1", E1) == 0


def test_a_stopped_e0_run_leaves_no_ground_truth_and_is_recorded_again_once_cleared(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # a's walk searches twice and ends; b's first search stops the run.
    store, raw = workspace(), tmp_path / "raw"
    store.faults[("POST", "/v1/search")] = [200, 200] + [503] * (rpl.RETRIES + 1)
    assert _record(store, tmp_path, "e0", E0) == 2
    assert not (raw / "ground_truth.json").exists()
    sent = len(store.requests)
    assert _record(store, tmp_path, "e1", E1) == 2
    assert "run --epoch e0 into this directory first" in capsys.readouterr().err
    assert _record(store, tmp_path, "e0", E0) == 2
    assert f"remove {raw / 'persons' / 'a' / 'e0'} to record e0 again" in capsys.readouterr().err
    assert len(store.requests) == sent
    shutil.rmtree(raw / "persons")
    assert _record(store, tmp_path, "e0", E0) == 0
    assert (raw / "ground_truth.json").is_file()
    assert _record(store, tmp_path, "e1", E1) == 0


def test_a_raw_recording_inside_the_repository_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store, inside = workspace(), Path(rpl.__file__).resolve().parents[2] / "unrecorded"
    assert _record(store, tmp_path, "e0", E0, raw=inside) == 2
    assert "inside the repository" in capsys.readouterr().err
    assert store.requests == [] and not inside.exists()


# Neutralizing

_SIGNED = "https://uploads.example.com/doc.pdf?X-Amz-Signature=5f2a&X-Amz-Expires=3600"
_ADDRESS = "robin.vale@acme.com"
_EXTERNAL = "https://downloads.acme.com/brief.pdf"
_LINK = "https://docs.acme.com/brief"


def _seeded() -> PageStore:
    """A workspace whose shared page holds a person, addresses, an external file, signed
    file URLs in a file block, the page's icon and cover and a files property, a text link,
    a page mention, a link mention and a mention of the person."""
    store = workspace()
    shared, a_only = object_id("shared"), object_id("a_only")
    mentions = [
        {
            "type": "mention",
            "mention": {"type": "user", "user": {"object": "user", "id": object_id("robin")}},
            "plain_text": "@Robin Vale",
            "href": None,
        },
        {
            "type": "mention",
            "mention": {"type": "page", "page": {"id": a_only}},
            "plain_text": "A Only",
            "href": f"https://www.notion.so/{a_only.replace('-', '')}",
        },
        {
            "type": "mention",
            "mention": {
                "type": "link_mention",
                "link_mention": {"href": _LINK, "icon_url": "https://docs.acme.com/icon.png"},
            },
            "plain_text": "Brief",
            "href": _LINK,
        },
    ]
    signed = {"url": _SIGNED, "expiry_time": "2026-03-02T10:00:00.000Z"}
    person = {
        "object": "user",
        "id": object_id("robin"),
        "name": "Robin Vale",
        "avatar_url": "https://avatars.example.com/robin.png",
        "type": "person",
        "person": {"email": _ADDRESS},
    }
    files = [{"name": "doc.pdf", "type": "file", "file": signed}]
    store.add(
        page(
            shared,
            "Shared",
            Owner={"id": "own", "type": "people", "people": [person]},
            Files={"id": "fil", "type": "files", "files": files},
        )
        | {"icon": {"type": "file", "file": signed}, "cover": {"type": "file", "file": signed}}
    )
    store.put(
        shared,
        paragraph(object_id("shared/text"), f"Write to {_ADDRESS.upper()} about it."),
        block(object_id("shared/file"), "file", {"caption": [], "type": "file", "file": signed}),
        block(
            object_id("shared/brief"),
            "file",
            {"caption": [], "type": "external", "external": {"url": _EXTERNAL}},
        ),
        block(
            object_id("shared/links"),
            "paragraph",
            {"rich_text": [*rich_text("the brief", _LINK), *mentions], "color": "default"},
        ),
    )
    return store


def test_neutralizing_replaces_every_upstream_value_with_one_map(tmp_path: Path) -> None:
    store = _seeded()
    raw = _recorded(store, tmp_path)
    assert rpl.main(["neutralize", str(raw), "--out", str(tmp_path / "set")]) == 0
    written = _files(tmp_path / "set")
    text = "".join(written.values())
    raw_ids = {object_id(name) for name in ("a_only", "exposed", "shared", "revoked", "robin")}
    for value in (*raw_ids, *(i.replace("-", "") for i in raw_ids), _ADDRESS, "Robin Vale"):
        assert value.lower() not in text.lower()
    for value in ("X-Amz-", "expiry_time", "avatars.example.com", "acme.com", "notion.so"):
        assert value not in text
    assert "user-1@example.test" in text and '"name": "user-1"' in text
    assert '"plain_text": "@user-1"' in text  # the mention takes the person's neutral name
    assert "https://files.example.test/" in text
    # A text link and its `href` take one neutral link, and every `href` is neutral.
    trees = list(_loaded(tmp_path / "set").values())
    links = {link["url"] for tree in trees for link in _values(tree, "link") if link}
    hrefs = {href for tree in trees for href in _values(tree, "href") if href}
    assert links and links <= hrefs
    assert all(href.startswith("https://pages.example.test/") for href in hrefs)
    # One raw id is one neutral id in the ground truth and in both persons' files.
    shared = json.loads(written["ground_truth.json"])["invariant"]["item"]
    for person in ("a", "b"):
        recorded = "".join(v for k, v in written.items() if k.startswith(f"persons/{person}/e0/"))
        assert f'"/v1/pages/{shared}"' in recorded


def test_neutralizing_keeps_the_verdict_of_a_seeded_workspace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = _recorded(_seeded(), tmp_path)
    capsys.readouterr()
    assert rpl.main(["judge", str(raw), "--json"]) == 0
    before = capsys.readouterr().out
    assert rpl.main(["neutralize", str(raw), "--out", str(tmp_path / "set")]) == 0
    assert rpl.main(["judge", str(tmp_path / "set"), "--json"]) == 0
    assert capsys.readouterr().out == before


def test_a_url_property_that_differs_still_differs_once_neutralized(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The property's value sits beside the property's own id, which is not the page's.
    store, shared = workspace(), object_id("shared")
    for token, url in (("token-a-e0", _LINK), ("token-b-e0", f"{_LINK}/draft")):
        link = {"id": "lnk", "type": "url", "url": url}
        store.views[token].pages[shared] = page(shared, "Shared", Link=link)
    raw = _recorded(store, tmp_path)
    assert rpl.main(["neutralize", str(raw), "--out", str(tmp_path / "set")]) == 0
    capsys.readouterr()
    assert rpl.main(["judge", str(tmp_path / "set")]) == 1
    printed = capsys.readouterr().out.splitlines()
    assert printed[0] == "person_listing notion failed content_invariance:content_differs"
    assert printed[-1] == "differs at $.properties.Link.url"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (f"Copied from {_SIGNED}", "a signed URL query"),
        # The map replaces an id standing alone; one run into letters is left as it was.
        (f"See ref{object_id('elsewhere').replace('-', '')}.", "an id the map did not produce"),
        ("Write @acme.com about it.", "an address outside example.test"),  # no local part
        ("Ask Robin Vale about it.", "a user's name"),
        ("ASK ROBIN VALE ABOUT IT.", "a user's name"),
    ],
)
def test_a_value_the_map_cannot_replace_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str, reason: str
) -> None:
    store = _seeded()
    store.put(object_id("a_only"), paragraph(object_id("a_only/text"), content))
    raw = _recorded(store, tmp_path)
    assert rpl.main(["neutralize", str(raw), "--out", str(tmp_path / "set")]) == 2
    assert f"still holds {reason}; nothing was written" in capsys.readouterr().err
    assert not (tmp_path / "set").exists()


@pytest.mark.parametrize(
    ("content", "code"), [("A patched, tedious annex.", 0), ("Ask pat or TED about it.", 2)]
)
def test_a_one_word_user_name_counts_only_as_a_word(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str, code: int
) -> None:
    # Every exchange holds a `path` key and every page a `created_time` one.
    store, shared = workspace(), object_id("shared")
    owners = [
        {"object": "user", "id": object_id(name), "name": name, "type": "person", "person": {}}
        for name in ("Pat", "Ted")
    ]
    store.add(page(shared, "Shared", Owners={"id": "own", "type": "people", "people": owners}))
    store.put(shared, paragraph(object_id("shared/text"), content))
    raw = _recorded(store, tmp_path)
    assert rpl.main(["neutralize", str(raw), "--out", str(tmp_path / "set")]) == code
    held = "still holds a user's name; nothing was written" in capsys.readouterr().err
    assert held == bool(code)


def test_neutralizing_a_directory_without_a_recording_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert rpl.main(["neutralize", str(tmp_path / "missing"), "--out", str(tmp_path / "set")]) == 2
    assert f"{tmp_path / 'missing'} holds no recording" in capsys.readouterr().err
    assert not (tmp_path / "set").exists()
