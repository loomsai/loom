"""A shared native source's `kind_options` against a running server and its ClickHouse:
`knowledge.source.update` writes them into the registry row's options beside the other
switches, list and inspect read them back with the item types they tag, a restated
value writes nothing, and a source a test stores with an option this build does not know
keeps it through an update."""

from __future__ import annotations

import json
from typing import Any

from tests.integration._resources import unique_org
from tests.integration._sources import CONFIG, NAME, put_source, seed_source
from tests.integration.test_knowledge_sources import _post
from tests.integration.test_source_mining_switch import _row

TAGGED = ["", "meeting_transcript"]  # a gdrive source's document item types


def _shown(url: str, named: dict[str, str]) -> list[tuple[Any, Any]]:
    """(`kind_options`, `author_tag_types`) as list and as inspect answer them."""
    listed = _post(url, "knowledge.source.list", {k: named[k] for k in ("org", "namespace")})
    assert listed.status_code == 200, listed.text
    [entry] = [e for e in listed.json()["sources"] if e["name"] == NAME]
    inspected = _post(url, "knowledge.source.inspect", named)
    assert inspected.status_code == 200, inspected.text
    answers = (entry, inspected.json())
    return [(a["kind_options"], a["author_tag_types"]) for a in answers]


def test_the_options_are_written_to_the_row_and_read_back(
    control_plane_url: str, ch_client: Any
) -> None:
    org, ns = unique_org("kopts"), "team-kopts"
    seed_source(ch_client, org, ns)
    named = {"org": org, "namespace": ns, "name": NAME}
    unset = ({"author_tags": None, "include_comments": False}, [])
    assert _shown(control_plane_url, named) == [unset, unset]

    on = {**named, "kind_options": {"author_tags": True}}
    answer = _post(control_plane_url, "knowledge.source.update", on)
    assert answer.status_code == 200, answer.text
    assert (answer.json()["kind_options"], answer.json()["author_tag_types"]) == (
        {"author_tags": True, "include_comments": False},
        TAGGED,
    )
    stored = _row(ch_client, org, ns)
    assert json.loads(stored["options_json"]) == {"kind_options": {"author_tags": True}}
    shown = ({"author_tags": True, "include_comments": False}, TAGGED)
    assert _shown(control_plane_url, named) == [shown] * 2

    # Sent again, and sent as null: nothing is written.
    for same in (on, {**named, "kind_options": {"author_tags": None}}):
        again = _post(control_plane_url, "knowledge.source.update", same)
        assert again.status_code == 200, again.text
        assert _row(ch_client, org, ns)["version"] == stored["version"]

    # Another switch keeps the options beside it.
    off = _post(control_plane_url, "knowledge.source.update", {**named, "mine_decisions": False})
    assert off.status_code == 200, off.text
    options = json.loads(_row(ch_client, org, ns)["options_json"])
    assert options == {"mine_decisions": False, "kind_options": {"author_tags": True}}

    # The comments option is written beside the author tags, which it leaves as stored.
    comments = {**named, "kind_options": {"include_comments": True}}
    answer = _post(control_plane_url, "knowledge.source.update", comments)
    assert answer.status_code == 200, answer.text
    options = json.loads(_row(ch_client, org, ns)["options_json"])
    assert options["kind_options"] == {"author_tags": True, "include_comments": True}
    shown = ({"author_tags": True, "include_comments": True}, TAGGED)
    assert _shown(control_plane_url, named) == [shown] * 2


def test_an_option_this_build_does_not_know_survives_an_update(
    control_plane_url: str, ch_client: Any
) -> None:
    org, ns = unique_org("kopts"), "team-kopts"
    seed_source(ch_client, org, ns)
    named = {"org": org, "namespace": ns, "name": NAME}
    row = _row(ch_client, org, ns)
    later = {"kind_options": {"later_option": "kept"}}
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ns,
            "name": NAME,
            "source_id": row["source_id"],
            "kind": "gdrive",
            "config_json": json.dumps(CONFIG),
            "credential_enc": row["credential_enc"],
            "created_by": "alice",
            "active": True,
            "options_json": json.dumps(later),
        },
    )
    assert _row(ch_client, org, ns)["version"] > row["version"]
    # The answer names only the options this build declares.
    assert _shown(control_plane_url, named)[0] == (
        {"author_tags": None, "include_comments": False},
        [],
    )

    on = {**named, "kind_options": {"author_tags": False}}
    answer = _post(control_plane_url, "knowledge.source.update", on)
    assert answer.status_code == 200, answer.text
    options = json.loads(_row(ch_client, org, ns)["options_json"])
    assert options == {"kind_options": {"later_option": "kept", "author_tags": False}}
