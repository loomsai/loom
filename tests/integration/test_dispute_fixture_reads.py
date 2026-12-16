"""The dispute cases of one definition on `memory.search`, `search.query`,
`context.pack` and `memory.ask`, through a real store: the same revision of the served
definition carries the same mark and the same other claim on all four, a claim the
caller may not read is absent from all four, a decision holds for the two texts it was
made on and an edit reopens it on all four, and a read after a rewrite serves the
revision that is then current.

The cases run once, in an application `dispute_fixture` owns, where the prompt an ask
gives its reader is recorded; each test judges its own case from what that run
observed. An ask is judged by its hit and that prompt, never by the text a model wrote.
The last test reads through the running server while the pair is allowed, the other
claim is edited and the allow is withdrawn."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration import dispute_fixture as fixture  # noqa: E402
from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import ch_target, unique_org  # noqa: E402

READS = fixture.READS
# The reads that print text: `memory.search` serves its hit alone.
PRINTED = ("search.query", "context.pack", "memory.ask")
DEFINITIONS_NOTE, LATEST_WORD_NOTE = "DEFINITIONS OF ONE NAME:", "LATEST WORD:"


@pytest.fixture(scope="module")
def observed() -> dict[str, Any]:
    """What each case observed, from one run of them all. The run is a second Loom
    process on the store, so a test that takes it is marked `lite_zero_server_uuid`."""
    ch_target()
    return fixture.run_cases({name: unique_org("dispute-case") for name in fixture.CASES})


def _case(observed: dict[str, Any], name: str) -> dict[str, Any]:
    case = dict(observed[name])
    assert "error" not in case, case["error"]
    return case


def _agreed(reads: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The mark the four reads serve for the definition. Fails when a read failed,
    served another definition, could not read its mark, or disagrees with
    `memory.search` on the mark, the dispute object or a field of the other claim, or
    when the ask recorded no reader prompt, which leaves nothing of it to judge."""
    marks = {}
    for op in READS:
        seen = reads[op]
        assert seen["status"] == 200, (op, seen["answer"])
        assert seen["served"] == fixture.SERVED_KEY and not seen["unread"], (op, seen["served"])
        marks[op] = fixture.mark(seen)
    for op in READS:
        assert marks[op] == marks["memory.search"], (op, marks[op], marks["memory.search"])
    assert reads["memory.ask"]["system"], "the ask recorded no reader prompt"
    return marks["memory.search"]


def _other(mark: dict[str, Any], row: dict[str, Any], body: str) -> dict[str, Any]:
    """The one other claim of `mark`. Fails when it is not the revision `row` that
    `memory.get` served, with the text `body` and its writer."""
    (other,) = mark["others"]
    assert (other["memory_key"], other["version"], other["content_sha256"], other["body"]) == (
        fixture.OTHER_KEY,
        row["version"],
        row["content_sha256"],
        body,
    )
    # The writer of the other claim, who is not the administrator who promoted.
    assert other["actor"] == "process:analyst"
    return other


def _printed(reads: dict[str, dict[str, Any]], lead: str, body: str) -> None:
    """Fails when a read that prints text does not print the other claim once, as an
    item that starts with `lead`, or leaves out the claim's text."""
    for op in PRINTED:
        items = reads[op]["items"]
        assert len(items) == 1 and items[0].startswith(lead), (op, items)
        assert body in reads[op]["text"], (op, body)


def _alone(reads: dict[str, dict[str, Any]]) -> None:
    """Fails when a read serves a dispute object, prints an item for another claim, or
    prints a word of a dispute."""
    for op in READS:
        seen = reads[op]
        assert (seen["object"], seen["others"], seen["items"]) == (False, [], []), op
        for word in ("DISPUTED with", "ALTERNATIVE to", "BOTH APPLY with", fixture.OTHER_KEY):
            assert word not in seen["text"], (op, word)


@pytest.mark.lite_zero_server_uuid
def test_same_scope_thirty_and_ninety_days_is_unresolved_on_every_read(
    observed: dict[str, Any],
) -> None:
    """Two definitions of one name with no declared scope. Fails when a read serves
    anything but `unresolved` and `suspected`, when the reads carry different other
    claims, when the pack, the search text or the reader's prompt does not print the
    ninety-day claim as an item marked `DISPUTED with`, or when the reader of a
    question about the current status is told that a later date decides. One
    definition with no other claim is the control: its reader is told so."""
    case = _case(observed, "same_scope")
    mark = _agreed(case["reads"])
    assert (mark["dispute"], mark["state"]) == ("unresolved", "suspected")
    assert (mark["names"], mark["applies_to"]) == (["active user"], {})
    _other(mark, case["other"], fixture.NINETY["body"])
    _printed(case["reads"], "DISPUTED with", fixture.NINETY["body"])
    ask = case["reads"]["memory.ask"]
    assert fixture.THIRTY["body"] in ask["text"] and fixture.NINETY["body"] in ask["text"]
    assert DEFINITIONS_NOTE in ask["system"] and LATEST_WORD_NOTE not in ask["system"]
    latest = case["latest"]
    assert (latest["served"], latest["dispute"]) == (fixture.SERVED_KEY, "unresolved")
    assert DEFINITIONS_NOTE in latest["system"] and LATEST_WORD_NOTE not in latest["system"]
    alone = _case(observed, "alone")
    assert _agreed(alone["reads"])["dispute"] == "none"
    _alone(alone["reads"])
    latest = alone["latest"]
    assert (latest["served"], latest["dispute"]) == (fixture.SERVED_KEY, "none")
    assert LATEST_WORD_NOTE in latest["system"] and DEFINITIONS_NOTE not in latest["system"]


@pytest.mark.lite_zero_server_uuid
def test_a_team_specific_difference_is_not_called_disputed_and_both_are_served(
    observed: dict[str, Any],
) -> None:
    """The two definitions declare different teams. Fails when a read serves anything
    but `none` and `alternatives`, leaves out either scope, prints the other claim
    under another lead than `ALTERNATIVE to`, or says "disputed" in what it prints."""
    case = _case(observed, "team_difference")
    mark = _agreed(case["reads"])
    assert (mark["dispute"], mark["state"]) == ("none", "alternatives")
    assert mark["applies_to"] == {"team": "Growth"}
    other = _other(mark, case["other"], fixture.NINETY["body"])
    assert other["applies_to"] == {"team": "Finance"}
    _printed(case["reads"], "ALTERNATIVE to", fixture.NINETY["body"])
    for op in READS:
        seen = case["reads"][op]
        assert "disputed" not in seen["text"].lower(), op
        for team in ("Growth", "Finance") if op in PRINTED else ():
            assert f"team={team}" in seen["text"], (op, team)
    # The reader is still told to state each definition and to prefer none.
    assert DEFINITIONS_NOTE in case["reads"]["memory.ask"]["system"]


@pytest.mark.lite_zero_server_uuid
def test_an_inaccessible_competing_claim_reads_as_absent(observed: dict[str, Any]) -> None:
    """The competing definition is labelled `high`, and the namespace's definitions
    count it as skipped before any read. Fails when a read serves anything but `none`
    with no object and no item, or when an answer or a prompt holds the row's words,
    its key, its id, its version or its hash."""
    case = _case(observed, "inaccessible")
    assert case["skipped"] == 1
    mark = _agreed(case["reads"])
    assert (mark["dispute"], mark["object"]) == ("none", False)
    _alone(case["reads"])
    high = case["high"]
    assert high["memory_id"] and high["version"] and high["content_sha256"]
    secrets = [fixture.VAULT_WORDS, fixture.VAULT_KEY, "vault", high["memory_id"]]
    secrets += [str(high["version"]), high["content_sha256"]]
    for op in READS:
        seen = case["reads"][op]
        for secret in secrets:
            for part in ("answer", "text", "system"):
                assert secret not in seen[part], (op, part, secret)
    # One definition, proven alone: the reader is given no note on definitions.
    assert DEFINITIONS_NOTE not in case["reads"]["memory.ask"]["system"]


@pytest.mark.lite_zero_server_uuid
def test_a_narrowed_token_gets_unknown_and_no_claim(observed: dict[str, Any]) -> None:
    """The dispute a whole-namespace reader is served, read with a token narrowed to
    one user. Fails when a read of that token fails, serves no hit, serves anything
    but `unknown`, carries the object, the other claim's key or its text, or when the
    ask's reader is not told how to read definitions of one name."""
    case = _case(observed, "narrowed")
    whole = _agreed(case["reads"])
    assert (whole["dispute"], whole["state"]) == ("unresolved", "suspected")
    mark = _agreed(case["narrowed"])
    assert (mark["dispute"], mark["object"]) == ("unknown", False)
    _alone(case["narrowed"])
    for op in READS:
        seen = case["narrowed"][op]
        for part in ("answer", "text"):
            assert fixture.NINETY["body"] not in seen[part], (op, part)
            assert fixture.OTHER_KEY not in seen[part], (op, part)
        assert fixture.THIRTY["body"] in seen["excerpt"] + seen["text"], op
    assert DEFINITIONS_NOTE in case["narrowed"]["memory.ask"]["system"]


@pytest.mark.lite_zero_server_uuid
def test_ingesting_the_same_text_twice_changes_nothing(observed: dict[str, Any]) -> None:
    """Both definitions are written again with the same text, before and after the
    pair is allowed. Fails when the second write leaves a second dispute, another
    state, or another content hash on a read, or when it reopens the allowed pair."""
    case = _case(observed, "repeated")
    first, again = _agreed(case["first"]), _agreed(case["again"])
    assert case["disputes"] == 1
    assert (again["dispute"], again["state"]) == ("unresolved", "suspected")
    allowed, allowed_again = _agreed(case["allowed"]), _agreed(case["allowed_again"])
    assert (allowed_again["dispute"], allowed_again["state"]) == ("none", "allowed")
    for before, after in ((first, again), (allowed, allowed_again)):
        assert (after["dispute"], after["state"], after["names"]) == (
            before["dispute"],
            before["state"],
            before["names"],
        )
        assert [o["content_sha256"] for o in after["others"]] == [
            o["content_sha256"] for o in before["others"]
        ]
        assert [o["body"] for o in after["others"]] == [fixture.NINETY["body"]]


def _decided_then_edited(case: dict[str, Any], dispute: str, state: str, lead: str) -> None:
    before = _agreed(case["before"])
    assert (before["dispute"], before["state"]) == ("unresolved", "suspected")
    decided = _agreed(case["decided"])
    assert (decided["dispute"], decided["state"]) == (dispute, state)
    _other(decided, case["other"], fixture.NINETY["body"])
    _printed(case["decided"], lead, fixture.NINETY["body"])
    edited = _agreed(case["edited"])
    assert (edited["dispute"], edited["state"]) == ("unresolved", "suspected")
    assert case["edited_other"]["content_sha256"] != case["other"]["content_sha256"]
    _other(edited, case["edited_other"], fixture.SIXTY_BODY)
    _printed(case["edited"], "DISPUTED with", fixture.SIXTY_BODY)
    for op in READS:
        assert fixture.NINETY["body"] not in case["edited"][op]["answer"], op
        assert fixture.NINETY["body"] not in case["edited"][op]["text"], op


@pytest.mark.lite_zero_server_uuid
def test_an_edit_reopens_an_allowed_pair(observed: dict[str, Any]) -> None:
    """`conflicts.resolve` allows the two texts, then the other claim is edited.
    Fails when a read after the allow serves anything but `none` and `allowed` under
    the lead `BOTH APPLY with`, or when a read after the edit still serves the pair
    as allowed, or serves the text the decision was made on."""
    _decided_then_edited(_case(observed, "allow_then_edit"), "none", "allowed", "BOTH APPLY with")


@pytest.mark.lite_zero_server_uuid
def test_a_confirmed_disagreement_reads_unresolved_with_state_confirmed_until_an_edit(
    observed: dict[str, Any],
) -> None:
    """`conflicts.resolve` confirms that the two texts disagree, then the other claim
    is edited. Fails when a read after the confirm serves anything but `unresolved`
    and `confirmed`, or when a read after the edit still serves `confirmed`."""
    case = _case(observed, "confirm_then_edit")
    _decided_then_edited(case, "unresolved", "confirmed", "DISPUTED with")


@pytest.mark.lite_zero_server_uuid
def test_a_later_run_receives_the_resolved_revision_and_no_dispute(
    observed: dict[str, Any],
) -> None:
    """Three reads, each after a change. Fails when a read made after the other claim
    came to say the same serves a dispute or the claim's earlier text; when a read
    made after the served definition was rewritten and promoted serves its earlier
    text, cannot place the served copy among the claims (`unknown`), or misses the
    dispute that then stands; or when a read made after an allow of those two texts
    serves anything but `none` with the other claim at its current hash."""
    case = _case(observed, "later_run")
    first = _agreed(case["first"])
    assert (first["dispute"], first["state"]) == ("unresolved", "suspected")

    agreed = _agreed(case["agreed"])
    assert (agreed["dispute"], agreed["object"]) == ("none", False)
    _alone(case["agreed"])
    for op in READS:
        assert fixture.NINETY["body"] not in case["agreed"][op]["answer"], op
        assert fixture.NINETY["body"] not in case["agreed"][op]["text"], op

    # A mark other than `unknown` says the copy the read served is the claim that was
    # compared, by its hash: the rewritten definition, whose text every read prints.
    rewritten = _agreed(case["rewritten"])
    assert (rewritten["dispute"], rewritten["state"]) == ("unresolved", "suspected")
    _other(rewritten, case["other"], fixture.THIRTY["body"])
    _printed(case["rewritten"], "DISPUTED with", fixture.THIRTY["body"])
    for op in READS:
        seen = case["rewritten"][op]
        assert fixture.FORTY_FIVE_BODY in seen["excerpt"] + seen["text"], op
        assert fixture.THIRTY["body"] not in seen["excerpt"], op

    allowed = _agreed(case["allowed"])
    assert (allowed["dispute"], allowed["state"]) == ("none", "allowed")
    _other(allowed, case["other"], fixture.THIRTY["body"])
    _printed(case["allowed"], "BOTH APPLY with", fixture.THIRTY["body"])


@pytest.mark.lite_zero_server_uuid
def test_a_question_about_a_disputed_name_is_never_answered_from_a_stored_answer(
    observed: dict[str, Any],
) -> None:
    """The question is asked twice, each ask allowed a stored answer (`precedents`)
    and given a model answer that cites its hit, and what the first ask stores is
    written before the second is sent. Fails when either ask is served a stored
    answer. One definition with no other claim is the control: asked the same way, it
    is served a stored answer."""
    assert _case(observed, "alone")["stored"] == "precedent"
    assert _case(observed, "same_scope")["asked_twice"] == ["synthesized", "synthesized"]


# ---- the reads while the pair is allowed, the other claim is edited, the allow withdrawn

ROUNDS = 5
READERS_A_ROUND = 6
# The reads that are asked at once, the two a round waits for among them. A mark has a
# fifth of a second to be read, and a read that misses it serves `unknown`, which carries
# nothing to judge: two at once beside the writer leave it that time on a loaded machine.
READERS_AT_ONCE = 2


async def _call(caller: Any, op: str, **body: Any) -> dict[str, Any]:
    payload = {"org": caller.org, "namespace": caller.namespace, "agent": caller.agent, **body}
    result = await caller.transport.post_with_meta(f"/v1/{op}", payload)
    return dict(result.data)


async def test_the_cases_under_thirty_parallel_readers(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Five rounds: the pair is allowed on the two texts as they then read, the allow
    is held until a read serves it, the other claim is rewritten, and the allow is
    withdrawn, while six readers spread over the four reads ask for the definition,
    two at once. Fails when a read raises, when a dispute object carries a version,
    hash and text that are not one revision as written, or one superseded before the
    read was asked, when a read serves `allowed` beside a text no allow was yet made
    on, as a read of the rewritten claim would, when a read serves `none` with no
    object, when no read of a round serves its allow or its rewritten text, or when
    the reads after the last round do not all serve the last text as `suspected`."""
    from loom import Agent

    org, ns = unique_org("dispute-readers"), f"mark-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    agent = {"org": org, "namespace": ns, "api_key": tok}
    async with (
        Agent(agent="lead", base_url=control_plane_url, **agent) as admin,
        Agent(agent=fixture.READER, base_url=control_plane_url, **agent) as bot,
    ):

        async def define(key: str, value: dict[str, Any]) -> dict[str, Any]:
            row = {"agent": "-", "memory_key": key}
            await _call(admin, "memory.set", **row, value=value, memory_type="definition")
            return await _call(admin, "memory.get", **row)

        async def read(op: str) -> dict[str, Any]:
            out = await _call(bot, op, **fixture.read_body(op))
            return fixture.observation(op, out, ns)

        served = await define(fixture.SERVED_KEY, fixture.THIRTY)
        promote = {"memory_key": fixture.SERVED_KEY, "approved_sha256": served["content_sha256"]}
        await _call(admin, "memory.promote", agent="-", **promote)
        other = await define(fixture.OTHER_KEY, fixture.NINETY)

        async def marked() -> bool:
            return (await read("memory.search"))["state"] == "suspected"

        await eventually(marked, max_wait=30, description="the definition reads disputed")
        written = {other["version"]: (other["content_sha256"], fixture.NINETY["body"])}
        allowed: set[str] = set()
        # Each read, with the least version it may serve and the texts an allow had been
        # made on when it was answered.
        seen: list[tuple[int, str, dict[str, Any], frozenset[str]]] = []

        gate = asyncio.Semaphore(READERS_AT_ONCE)

        async def judged(floor: int, op: str) -> dict[str, Any]:
            async with gate:
                got = await read(op)
            seen.append((floor, op, got, frozenset(allowed)))
            return got

        async def decide(n: int, stands: dict[str, Any]) -> dict[str, Any]:
            """Allow the claim as it stands, rewrite it and withdraw the allow: the
            claim as rewritten, which no allow was made on."""
            # Noted before the call: a reader may be served the allow before it returns.
            allowed.add(stands["content_sha256"])
            out = await _call(
                admin,
                "conflicts.resolve",
                memory_id=served["memory_id"],
                peer_id=stands["memory_id"],
                decision="allow",
                reason="both windows are reported",
                approved_sha256=served["content_sha256"],
                peer_approved_sha256=stands["content_sha256"],
            )
            assert out["resolved"] is True, out

            # A read that serves the other claim first carries the pair's state too, and
            # is not judged: each wait ends on a read that served the definition.
            async def allow_read() -> bool:
                got = await judged(stands["version"], "memory.search")
                return (got["served"], got["state"]) == (fixture.SERVED_KEY, "allowed")

            await eventually(allow_read, max_wait=30, description="a read serves the allow")
            body = f"Signed in during the last {91 + n} days."
            row = await define(fixture.OTHER_KEY, {**fixture.NINETY, "body": body})
            written[row["version"]] = (row["content_sha256"], body)

            async def rewrite_read() -> bool:
                got = await judged(row["version"], "memory.search")
                versions = [claim["version"] for claim in got["others"]]
                return got["served"] == fixture.SERVED_KEY and versions == [row["version"]]

            # The allow still stands on the text the rewrite replaced.
            await eventually(rewrite_read, max_wait=30, description="a read serves the rewrite")
            keys = {"memory_key_a": fixture.SERVED_KEY, "memory_key_b": fixture.OTHER_KEY}
            out = await _call(admin, "conflicts.allowlist_remove", **keys, reason="rethink")
            assert out["removed"] is True, out
            return row

        for n in range(ROUNDS):
            # Every write acknowledged before the round is the least a read of it serves.
            floor = max(written)
            readers = [judged(floor, READS[i % len(READS)]) for i in range(READERS_A_ROUND)]
            other, *_ = await asyncio.gather(decide(n, other), *readers)
        # The thirty readers, and the two reads at least that each round waits for.
        assert len(seen) >= ROUNDS * (READERS_A_ROUND + 2) == 40 and len(written) == ROUNDS + 1

        carried = allowed_reads = 0
        for floor, op, got, allowed_then in seen:
            # A read that served another hit first, or none, carries no mark to judge.
            if got["served"] != fixture.SERVED_KEY:
                continue
            assert got["dispute"] in ("unresolved", "none", "unknown"), (op, got["dispute"])
            assert got["object"] or got["dispute"] == "unknown", (op, got["dispute"])
            for claim in got["others"]:
                carried += 1
                assert claim["memory_key"] == fixture.OTHER_KEY
                assert claim["version"] >= floor, (op, claim["version"], floor)
                assert (claim["content_sha256"], claim["body"]) == written[claim["version"]], op
                if got["state"] == "allowed":
                    allowed_reads += 1
                    assert got["dispute"] == "none"
                    assert claim["content_sha256"] in allowed_then, (op, claim["body"])
                else:
                    assert (got["dispute"], got["state"]) == ("unresolved", "suspected"), op
        served_reads = [got for _, _, got, _ in seen if got["served"] == fixture.SERVED_KEY]
        unknown = sum(1 for got in served_reads if got["dispute"] == "unknown")
        print(
            f"\n{len(served_reads)} of {len(seen)} reads served the definition: {carried} carried"
            f" the claim, {allowed_reads} of them as allowed, and {unknown} read unknown"
        )
        # Each round waited for a read of its allow and for one of its rewritten text.
        assert allowed_reads >= ROUNDS and carried >= 2 * ROUNDS, (allowed_reads, carried)

        last = max(written)

        async def settled() -> bool:
            marks = [fixture.mark(await read(op)) for op in READS]
            return all(
                (m["state"], [(o["version"], o["body"]) for o in m["others"]])
                == ("suspected", [(last, written[last][1])])
                for m in marks
            )

        await eventually(settled, max_wait=30, description="every read serves the last text")
