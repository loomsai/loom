"""`skill.usage` over HTTP: a fork's namespace is told when the skill it was forked from
serves another revision or none.

Two namespaces of one org: `original` holds a published skill and `target` holds its
published fork. Three kinds of caller read the target's report: one who reads both
namespaces, an administrator of the target alone, and the people who write the
original. These tests fail when the report of a reader of both namespaces lacks the
code or its sentence after the original publishes again or is archived, when a caller
with no role on the original is answered a code or the original's namespace, or when an
erasure of the original's namespace leaves the fork without `fork_original_gone` for a
token that still reaches the name.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*).
"""

from __future__ import annotations

from typing import Any

from tests.integration.test_skill_fork import _files, _Pair
from tests.integration.test_skill_fork import pair as pair

CHANGED = "The skill this one was forked from now serves another revision."
GONE = "The skill this one was forked from is no longer published."
NOT_COMPARED = (
    "Forks whose original is in a namespace this token cannot read are not compared with it: 1."
)


def _original_publishes(pair: _Pair, body: str, expected_revision: int) -> dict[str, Any]:
    """The next revision of the original, saved by one person and published by another."""
    author = pair.token("olga@example.test", "writer", [pair.original])
    reviewer = pair.token("omar@example.test", "admin", [pair.original])
    saved = pair.ok(
        "skill.save",
        author,
        pair.original,
        files=_files(pair, body),
        expected_revision=expected_revision,
    )
    assert saved["written"], saved
    assert pair.publish(reviewer, pair.original, saved).status_code == 200
    return saved


def _published_fork(pair: _Pair) -> None:
    """The original's revision 1 forked into the target by one person and published
    there by another."""
    pair.published_original(_files(pair))
    forker = pair.token("ada@example.test", "writer", pair.both)
    forked = pair.fork(forker)
    assert forked.status_code == 200 and forked.json()["written"] is True, forked.text
    reviewer = pair.token("tara@example.test", "admin", [pair.target])
    assert pair.publish(reviewer, pair.target, forked.json()).status_code == 200


def _reported(pair: _Pair, token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The target's report for `token`, and its one skill."""
    report = pair.ok("skill.usage", token, pair.target)
    [skill] = report["skills"]
    assert skill["name"] == pair.name
    return report, skill


def test_the_forks_owners_are_told_when_the_original_moves_on(pair: _Pair) -> None:
    """Publish, fork, publish the fork, then the original publishes revision 2 and is
    archived. Fails when a reader of both namespaces is answered no code or no sentence
    for either, a code before the original moved, or when an administrator of the
    target alone is answered a code, the original's namespace, or no count of the fork
    that was not compared."""
    _published_fork(pair)
    both = pair.token("vic@example.test", "viewer", pair.both)
    here = pair.token("tara@example.test", "admin", [pair.target])
    report, skill = _reported(pair, both)
    assert skill["stale"] == [] and "Forks" not in report["statement"]

    _original_publishes(pair, "Roll back with the tag before the last.", 1)

    report, skill = _reported(pair, both)
    assert skill["stale"] == ["fork_original_changed"]
    assert skill["statement"].endswith(CHANGED) and "Forks" not in report["statement"]
    answer = pair.post("skill.usage", here, pair.target)
    assert answer.status_code == 200 and pair.original not in answer.text, answer.text
    [withheld] = answer.json()["skills"]
    assert withheld["stale"] == [] and CHANGED not in withheld["statement"]
    assert answer.json()["statement"].endswith(NOT_COMPARED)

    archivist = pair.token("omar@example.test", "admin", [pair.original])
    pair.ok("skill.decide", archivist, pair.original, name=pair.name, decision="archive")

    report, skill = _reported(pair, both)
    assert skill["stale"] == ["fork_original_gone"]
    assert skill["statement"].endswith(GONE)
    _, withheld = _reported(pair, here)
    assert withheld["stale"] == []


def test_erasing_the_originals_namespace_marks_the_fork_gone_for_a_token_that_still_reaches_the_name(
    pair: _Pair, ch_client: Any
) -> None:
    """Fails when an erasure of the original's namespace leaves the fork with no code
    for a token whose claims still name that namespace, changes the fork, or tells a
    caller who never read the original anything but a count."""
    admin = pair.token("sa:fork-admin", "admin", pair.both, person=False)
    for namespace in pair.both:
        pair.ok("namespace.register", admin, namespace, owner_email="sa:fork-admin")
    _published_fork(pair)
    here = pair.token("tara@example.test", "admin", [pair.target])
    before = pair.rows(ch_client, pair.target)
    _, skill = _reported(pair, admin)
    assert skill["stale"] == []

    erased = pair.ok(
        "erasure.request",
        admin,
        pair.original,
        scope_type="namespace",
        scope_value=pair.original,
        requester="ops",
    )
    assert erased["status"] == "completed", erased
    assert pair.rows(ch_client, pair.original) == []

    _, skill = _reported(pair, admin)
    assert skill["stale"] == ["fork_original_gone"]
    assert skill["statement"].endswith(GONE)
    # The fork is the target's: the report wrote nothing and the erasure left its rows.
    assert pair.rows(ch_client, pair.target) == before
    answer = pair.post("skill.usage", here, pair.target)
    assert answer.status_code == 200 and pair.original not in answer.text, answer.text
    assert answer.json()["skills"][0]["stale"] == []
    assert answer.json()["statement"].endswith(NOT_COMPARED)
