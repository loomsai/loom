"""Corpus, scoring and reply parsing of bench/local_relation_extraction.py (no model)."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import types
from collections import Counter

import httpx
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import local_relation_extraction as lre

E = lre.Entity
RESULTS = pathlib.Path(__file__).resolve().parent / "results"


def _committed(run: str) -> pathlib.Path:
    return RESULTS / f"local_relation_extraction_{run}.json"


def _note(text: str, entities: list[lre.Entity], relations: list[lre.Relation]) -> lre.Note:
    return lre.Note("n", "plain", text, tuple(entities), tuple(relations))


TEXT = "checkout-api depends on ledger-db."
API, DB = E(0, 12, "service"), E(24, 33, "datastore")
GOLD = _note(TEXT, [API, DB], [lre.Relation(API, "depends_on", DB)])


def test_the_committed_fixture_is_what_the_templates_generate() -> None:
    generated = [lre.note_to_json(n) for n in lre.generate()]
    committed = [json.loads(line) for line in lre.FIXTURE.read_text().splitlines()]
    assert committed == generated


def test_every_label_is_a_span_of_its_note_and_fits_the_declared_types() -> None:
    notes = lre.load_notes(lre.FIXTURE)
    assert {n.category for n in notes} == set(lre.CATEGORIES)
    assert len({n.text for n in notes}) == len(notes)
    for raw, note in zip(lre.FIXTURE.read_text().splitlines(), notes, strict=True):
        for entity in json.loads(raw)["entities"]:
            assert note.text[entity["start"] : entity["end"]] == entity["text"]
            assert entity["type"] in lre.ENTITY_TYPES
        assert all(lre.signature_allows(r) for r in note.relations)
        if note.category == "undeclared":
            assert not note.relations


def test_a_word_that_names_no_entity_fits_its_sentence() -> None:
    fits = {"is deployed to ": lre._DEPLOY_TARGETS, "is written in ": lre._LANGUAGES}
    notes = lre.generate()
    for phrase, pool in fits.items():
        found = [n.text for n in notes if phrase in n.text]
        assert found, f"no note says {phrase!r}"
        for text in found:
            assert text.split(phrase)[1].rstrip(".") in pool, text


def test_exact_candidates_need_no_correction() -> None:
    c = lre.score_note(GOLD, lre.Extraction(list(GOLD.entities), list(GOLD.relations)))
    assert (c.entity_tp, c.relation_tp, c.corrections) == (2, 1, 0)
    assert lre.summarize(c)["span_accuracy"] == 1.0


def test_a_reversed_relation_is_one_wrong_direction_and_one_correction() -> None:
    reversed_ = lre.Relation(E(0, 12, "datastore"), "depends_on", E(24, 33, "service"))
    wrong_types = lre.score_note(GOLD, lre.Extraction([], [reversed_]))
    assert wrong_types.wrong_direction == 0, "endpoint types differ: not the labeled relation"

    two_services = _note(
        "cart-service depends on rate-limiter.",
        [E(0, 12, "service"), E(24, 36, "service")],
        [lre.Relation(E(0, 12, "service"), "depends_on", E(24, 36, "service"))],
    )
    flipped = lre.Relation(E(24, 36, "service"), "depends_on", E(0, 12, "service"))
    c = lre.score_note(two_services, lre.Extraction(list(two_services.entities), [flipped]))
    assert (c.relation_fp, c.relation_fn, c.wrong_direction, c.corrections) == (1, 1, 1, 1)


def test_a_wrong_boundary_costs_span_accuracy_not_the_relation() -> None:
    short = E(0, 8, "service")
    got = lre.Extraction([short, DB], [lre.Relation(short, "depends_on", DB)])
    c = lre.score_note(GOLD, got)
    assert (c.entity_tp, c.entity_fp, c.entity_fn) == (1, 1, 1)
    assert (c.span_exact, c.span_overlap, c.relation_tp, c.corrections) == (1, 2, 1, 1)


def test_a_skipped_note_scores_as_no_candidates_and_lowers_coverage() -> None:
    c = lre.score_note(GOLD, None)
    assert (c.answered, c.entity_fn, c.relation_fn, c.corrections) == (0, 2, 1, 3)
    assert lre.summarize(c)["coverage"] == 0.0


def test_the_rules_arm_drops_a_negated_dependency() -> None:
    arm = lre.RulesArm()
    assert arm.extract("Checkout-api no longer depends on ledger-db.").relations == []
    kept = arm.extract("The payments team owns checkout-api.").relations
    assert [(r.head.type, r.type, r.tail.type) for r in kept] == [("service", "owned_by", "team")]


def test_a_chat_reply_becomes_spans_and_drops_what_the_note_does_not_hold() -> None:
    reply = (
        'Here you go: {"entities": [{"text": "Checkout-API", "type": "service"},'
        ' {"text": "ledger-db", "type": "datastore"}, {"text": "billing", "type": "service"},'
        ' {"text": "ledger-db", "type": "region"}],'
        ' "relations": [{"head": "checkout-api", "type": "depends_on", "tail": "ledger-db"},'
        ' {"head": "ledger-db", "type": "depends_on", "tail": "checkout-api"},'
        ' {"head": "checkout-api", "type": "deployed_to", "tail": "ledger-db"}]}'
    )
    got = lre.parse_chat_reply(TEXT, reply)
    assert got.entities == [API, DB]
    assert got.relations == [lre.Relation(API, "depends_on", DB)]


def test_a_span_model_answer_becomes_spans_and_drops_untyped_or_undeclared_relations() -> None:
    def span(start: int, end: int) -> dict[str, object]:
        return {"text": TEXT[start:end], "start": start, "end": end}

    found = {
        "entities": {
            "service": [span(0, 12)],
            "datastore": [span(24, 33)],
            "region": [span(0, 12)],
        },
        "relation_extraction": {
            "depends_on: a service depends on another service or datastore": [
                {"head": span(0, 12), "tail": span(24, 33)},
                {"head": span(0, 12), "tail": span(13, 23)},
            ],
            "depends_on": [],
            "owned_by": [{"head": span(24, 33), "tail": span(0, 12)}],
            "deployed_to": [{"head": span(0, 12), "tail": span(24, 33)}],
        },
    }
    got = lre.parse_span_output(TEXT, found)
    assert got.entities == [API, DB]
    assert got.relations == [lre.Relation(API, "depends_on", DB)]
    assert got.untyped_endpoint_relations == 1, "the pair whose tail is typed nowhere"


UNLISTED_TAIL = json.dumps(
    {
        "entities": [{"text": "checkout-api", "type": "service"}],
        "relations": [
            {"head": "checkout-api", "type": "depends_on", "tail": "ledger-db"},
            {"head": "checkout-api", "type": "depends_on", "tail": "orders-postgres"},
            {"head": "checkout-api", "type": "deployed_to", "tail": "ledger-db"},
        ],
    }
)


def test_a_chat_relation_whose_endpoint_is_listed_as_no_entity_is_dropped_and_counted() -> None:
    got = lre.parse_chat_reply(TEXT, UNLISTED_TAIL)
    assert got.entities == [API] and got.relations == []
    # Only the declared relation whose unlisted endpoint the note holds: `orders-postgres`
    # is not in the note and `deployed_to` is not a declared relation.
    assert got.untyped_endpoint_relations == 1
    listed = lre.parse_chat_reply(
        TEXT, UNLISTED_TAIL.replace("}],", '}, {"text": "ledger-db", "type": "datastore"}],', 1)
    )
    assert listed.relations == [lre.Relation(API, "depends_on", DB)]
    assert listed.untyped_endpoint_relations == 0


def test_a_span_relation_whose_endpoint_is_listed_as_no_entity_is_dropped_and_counted() -> None:
    head = {"text": "checkout-api", "start": 0, "end": 12}
    tail = {"text": "ledger-db", "start": 24, "end": 33}
    found = {
        "entities": {"service": [head]},
        "relation_extraction": {
            "depends_on": [{"head": head, "tail": tail}],
            "deployed_to": [{"head": head, "tail": tail}],
        },
    }
    got = lre.parse_span_output(TEXT, found)
    assert got.entities == [API] and got.relations == []
    assert got.untyped_endpoint_relations == 1


def test_a_model_arm_reports_the_relations_it_dropped_for_an_untyped_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def model_server(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": UNLISTED_TAIL}}]})

    chat = lre.ChatArm("http://model.test/v1", "m", 5)
    chat._client = httpx.Client(transport=httpx.MockTransport(model_server))
    monkeypatch.setattr(lre, "build_arm", lambda name, notes, args: chat)
    result = lre.run_arm("chat", [GOLD, GOLD], argparse.Namespace())
    assert result["untyped_endpoint_relations"] == 2
    assert (result["relation_recall"], result["relation_false_positives"]) == (0.0, 0)

    head = {"text": "checkout-api", "start": 0, "end": 12}
    tail = {"text": "ledger-db", "start": 24, "end": 33}
    found = {
        "entities": {"service": [head]},
        "relation_extraction": {"depends_on": [{"head": head, "tail": tail}]},
    }
    spans = lre.SpansArm("model", 0.5)
    spans._model = types.SimpleNamespace(extract=lambda text, schema, **kw: found)
    spans.extract(TEXT)
    assert spans.extra["untyped_endpoint_relations"] == 1

    # Loom stated writes the span model's candidates, so it reports what that answer lost.
    stated = lre.LoomStatedArm([GOLD], "http://loom.test", "run", spans)
    stated._post = lambda op, body, attempts=1: {"rows": []}
    stated.extract(TEXT)
    assert stated.extra["untyped_endpoint_relations"] == 1


def test_an_arm_whose_model_cannot_be_loaded_is_reported_unavailable() -> None:
    args = argparse.Namespace(
        chat_base_url="http://127.0.0.1:9", chat_model="", chat_timeout_s=1, chat_token_env=""
    )
    result = lre.run_arm("chat", [GOLD], args)
    assert result == {
        "arm": "chat",
        "available": False,
        "reason": "no --chat-model",
        "coverage": 0.0,
    }
    assert "unavailable: no --chat-model" in lre.render_report([result])


def test_every_negation_in_the_fixture_labels_the_relation_it_denies() -> None:
    notes = lre.load_notes(lre.FIXTURE)
    denying = [n for n in notes if n.denied]
    assert {n.negation for n in denying} == set(lre.NEGATION_FORMS)
    assert all(n.negation for n in notes if n.category == "negated")
    for note in denying:
        assert note.negation in note.text or note.negation == "owned by X, not Y"
        for rel in note.denied:
            assert {rel.head, rel.tail} <= set(note.entities) and lre.signature_allows(rel)
        assert not set(note.denied) & set(note.relations)


class _DenyingArm:
    """States every labeled and every denied relation, as a model that ignores negation would,
    plus one relation that is wrong but not denied."""

    in_process = True
    version = "test"

    def __init__(self, notes: list[lre.Note]) -> None:
        self._by_text = {n.text: n for n in notes}

    def load(self) -> None:
        pass

    def extract(self, text: str) -> lre.Extraction:
        note = self._by_text[text]
        head = note.entities[0]
        unrelated = lre.Relation(head, "depends_on", lre.Entity(head.start, head.end, "datastore"))
        return lre.Extraction(list(note.entities), [*note.relations, *note.denied, unrelated])


def test_only_denied_relations_count_as_wrong_edges_by_wording(monkeypatch) -> None:
    one_per_form = {n.negation: n for n in lre.generate() if n.denied}
    notes = [*one_per_form.values(), GOLD]
    monkeypatch.setattr(lre, "build_arm", lambda name, notes, args: _DenyingArm(notes))
    result = lre.run_arm("spans", notes, argparse.Namespace())
    assert result["denied_relations_extracted"] == dict.fromkeys(lre.NEGATION_FORMS, 1)
    report = lre.render_report([result])
    assert "Denied relations extracted (wrong graph edges), by wording:" in report
    assert "| spans | " + " | ".join(["1"] * len(lre.NEGATION_FORMS)) + " |" in report


def test_relation_false_positives_get_a_cue_free_column_when_the_dataset_has_one(
    monkeypatch,
) -> None:
    cue_free = next(n for n in lre.load_notes(lre.TYPED_FIXTURE) if n.category == lre.CUE_FREE)
    monkeypatch.setattr(lre, "build_arm", lambda name, notes, args: _DenyingArm(notes))
    result = lre.run_arm("spans", [GOLD, cue_free], argparse.Namespace())
    assert result["by_category"][lre.CUE_FREE]["relation_false_positives"] == 1
    report = lre.render_report([result])
    assert "| arm | " + " | ".join((*lre.CATEGORIES, lre.CUE_FREE)) + " |" in report
    assert "| spans | 1 | - | - | - | - | - | 1 |" in report
    plain = lre.render_report([lre.run_arm("spans", [GOLD], argparse.Namespace())])
    assert "| arm | " + " | ".join(lre.CATEGORIES) + " |\n" in plain
    # A run with repeats labels each row with its repeat.
    again = lre.render_report([{**result, "repeat": 0}, {**result, "repeat": 2}])
    assert "| spans r0 | 1 |" in again and "| spans r2 | 1 |" in again


def test_a_denied_relation_counts_whatever_type_its_endpoints_are_given() -> None:
    note = next(n for n in lre.generate() if n.denied)
    denied = note.denied[0]
    retyped = lre.Relation(
        denied.head, denied.type, lre.Entity(denied.tail.start, denied.tail.end, "other")
    )
    assert lre.denied_extracted(note, lre.Extraction([], [retyped])) == 1
    flipped = lre.Relation(denied.tail, denied.type, denied.head)
    assert lre.denied_extracted(note, lre.Extraction([], [flipped])) == 0


def test_a_chat_reply_that_opens_with_an_empty_object_is_read_from_the_answer_after_it() -> None:
    reply = '{}\n{"entities": [{"text": "checkout-api", "type": "service"}], "relations": []}'
    assert lre.parse_chat_reply(TEXT, reply).entities == [API]


def test_a_short_name_listed_first_leaves_the_longer_name_its_span() -> None:
    text = "cart depends on cart-service."
    reply = json.dumps(
        {
            "entities": [
                {"text": "cart", "type": "service"},
                {"text": "cart-service", "type": "service"},
            ]
        }
    )
    assert lre.parse_chat_reply(text, reply).entities == [E(0, 4, "service"), E(16, 28, "service")]


def test_a_brace_in_the_prose_around_a_chat_answer_does_not_skip_the_note() -> None:
    answer = '{"entities": [{"text": "checkout-api", "type": "service"}]}'
    assert lre.parse_chat_reply(TEXT, "Types: {service}. " + answer).entities == [API]


def _fact(subject: str, relation: str, obj: str) -> dict[str, object]:
    return {"subject": subject, "relation": relation, "object": obj}


OWNED = _note(
    "The payments team owns cart-service, which depends on ledger-db.",
    [E(4, 17, "team"), E(23, 35, "service"), E(54, 63, "datastore")],
    [],
)
TEAM, CART, LEDGER = OWNED.entities


def test_a_loom_triple_becomes_a_declared_relation_between_the_stated_entities() -> None:
    got = lre.parse_loom_facts(
        OWNED.text,
        OWNED.entities,
        [
            _fact("payments team", "own", "cart_service"),
            _fact("cart-service", "depend_on", "ledger_db"),
        ],
    )
    assert got.relations == [
        lre.Relation(CART, "owned_by", TEAM),
        lre.Relation(CART, "depends_on", LEDGER),
    ]
    assert got.entities == [TEAM, CART, LEDGER]
    backs = lre.parse_loom_facts(
        OWNED.text, OWNED.entities, [_fact("ledger-db", "back", "cart-service")]
    )
    assert backs.relations == [lre.Relation(CART, "depends_on", LEDGER)]
    spaced = lre.parse_loom_facts(
        OWNED.text, OWNED.entities, [_fact("cart service", "depend_on", "ledger db")]
    )
    assert spaced.relations == [lre.Relation(CART, "depends_on", LEDGER)]
    text = "cart_service depends on ledger_db."
    cart, ledger = E(0, 12, "service"), E(24, 33, "datastore")
    for subject, obj in (("cart-service", "ledger db"), ("cart service", "ledger-db")):
        got = lre.parse_loom_facts(text, [cart, ledger], [_fact(subject, "depend_on", obj)])
        assert got.relations == [lre.Relation(cart, "depends_on", ledger)]


def test_a_loom_triple_of_another_relation_or_naming_no_stated_entity_is_dropped() -> None:
    got = lre.parse_loom_facts(
        OWNED.text,
        OWNED.entities,
        [
            _fact("cart-service", "deploy_to", "ledger-db"),
            _fact("billing", "own_by", "payments team"),
        ],
    )
    assert got == lre.Extraction([], [])


def test_a_stored_name_takes_the_span_and_type_of_the_stated_entity_it_names() -> None:
    text = "Audit-postgres is owned by the risk team."
    stated = [E(0, 14, "service"), E(31, 40, "team")]
    got = lre.parse_loom_facts(text, stated, [_fact("audit-postgre", "own_by", "risk team")])
    assert got.relations == [lre.Relation(*stated[:1], "owned_by", stated[1])]


def test_a_declared_triple_the_parse_rejects_is_counted_and_read_reversed() -> None:
    owned = _note(OWNED.text, list(OWNED.entities), [lre.Relation(CART, "owned_by", TEAM)])
    rows = [
        _fact("payments team", "own_by", "cart-service"),
        _fact("cart-service", "depend_on", "ledger-db"),
        _fact("cart-service", "deploy_to", "ledger-db"),
    ]
    assert lre.rejected_rows(owned, owned.entities, rows) == {
        "declared": 2,
        "rejected": 1,
        "reversed": 1,
    }


def test_stated_relations_are_written_as_the_note_words_them() -> None:
    rel = lre.Relation(CART, "owned_by", TEAM)
    assert lre.stated_facts(OWNED.text, [rel]) == [["cart-service", "owned_by", "payments team"]]


def test_a_stored_name_is_read_as_the_stated_entity_it_spells_whose_type_fits_the_relation() -> (
    None
):
    text = "The billing team owns billing."
    team, billing = E(4, 16, "team"), E(22, 29, "service")
    stated = [team, E(4, 11, "service"), E(22, 29, "datastore"), billing]
    got = lre.parse_loom_facts(text, stated, [_fact("billing", "own_by", "billing team")])
    assert got.relations == [lre.Relation(E(22, 29, "datastore"), "owned_by", team)]


def test_a_relation_read_back_between_the_same_names_is_not_lost() -> None:
    text = "The atlas team owns atlas."
    team = E(4, 14, "team")
    written = lre.Relation(E(4, 9, "service"), "owned_by", team)
    back = lre.Relation(E(20, 25, "datastore"), "owned_by", team)
    assert lre.lost_in_graph(text, [written], [back]) == []
    assert lre.lost_in_graph(text, [written], []) == [written]


def test_each_step_of_a_source_s_life_passes_only_when_the_graph_holds_what_it_states() -> None:
    owned, depends = lre.Relation(CART, "owned_by", TEAM), lre.Relation(CART, "depends_on", LEDGER)
    both = [
        _fact("payments team", "own", "cart-service"),
        _fact("cart-service", "depend_on", "ledger-db"),
    ]
    reads = {
        "set": (both, ["ledger-db", "payments team"]),
        "revise_at_once": (both, ["ledger-db", "payments team"]),
        "revise": (both[1:], ["ledger-db"]),
        "delete": (both[1:], ["ledger-db"]),
        "erase": ([], []),
    }
    verdict = lre.judge_retire(OWNED.text, [owned, depends], [owned], reads)
    assert verdict == {
        "set": True,
        "revise_at_once": False,
        "revise": True,
        "revise_walk": True,
        "delete": False,
        "delete_walk": False,
        "erase": True,
    }
    reads["revise"] = (both[1:], ["ledger-db", "payments team"])
    assert not lre.judge_retire(OWNED.text, [owned, depends], [owned], reads)["revise_walk"]


def test_a_delete_is_judged_on_the_listing_and_on_the_walk_apart() -> None:
    owned, depends = lre.Relation(CART, "owned_by", TEAM), lre.Relation(CART, "depends_on", LEDGER)
    kept = [_fact("cart-service", "depend_on", "ledger-db")]
    reads = {"delete": ([], ["ledger-db"]), "erase": ([], ["ledger-db"])}
    verdict = lre.judge_retire(OWNED.text, [owned, depends], [owned], reads)
    assert verdict == {"delete": True, "delete_walk": False, "erase": False}
    reads = {"delete": (kept, []), "erase": ([], [])}
    verdict = lre.judge_retire(OWNED.text, [owned, depends], [owned], reads)
    assert verdict == {"delete": False, "delete_walk": True, "erase": True}


def test_a_walk_read_with_its_hops_is_judged_as_its_names_are() -> None:
    owned, depends = lre.Relation(CART, "owned_by", TEAM), lre.Relation(CART, "depends_on", LEDGER)
    kept = [_fact("cart-service", "depend_on", "ledger-db")]
    names = {
        "revise": (kept, ["depend", "ledger-db", "payments team"]),
        "delete": (kept, ["depend", "ledger-db", "payments team"]),
    }
    hops = {
        step: (rows, {"depend": 1, "ledger-db": 1, "payments team": 2})
        for step, (rows, _) in names.items()
    }
    by_name = lre.judge_retire(OWNED.text, [owned, depends], [owned], names)
    assert lre.judge_retire(OWNED.text, [owned, depends], [owned], hops) == by_name
    assert by_name == {"revise": True, "revise_walk": False, "delete": False, "delete_walk": False}

    def hop(nodes: object) -> int | None:
        return lre.dropped_endpoint_hop(OWNED.text, [owned, depends], [owned], nodes)

    assert hop(hops["revise"][1]) == 2
    assert hop({"ledger-db": 1}) is None, "the walk does not reach the dropped endpoint"
    assert hop(names["revise"][1]) is None, "a walk stored as names holds no hop"


def test_a_graph_read_keeps_the_hop_of_each_node_of_the_walk() -> None:
    sent: list[tuple[str, dict[str, object]]] = []

    def post(op: str, body: dict[str, object]) -> dict[str, object]:
        sent.append((op, body))
        if op == "facts.list":
            return {"rows": [_fact("cart-service", "depend_on", "ledger-db")]}
        return {
            "nodes": [
                {"entity": "ledger-db", "hop": 1, "cumulative_weight": 1.0},
                {"entity": "payments team", "hop": 2, "cumulative_weight": 0.5},
            ]
        }

    rows, nodes = lre._read_graph(types.SimpleNamespace(_post=post), "ns", "cart-service")
    assert rows == [_fact("cart-service", "depend_on", "ledger-db")]
    assert nodes == {"ledger-db": 1, "payments team": 2}
    assert list(nodes) == ["ledger-db", "payments team"], "the walk's order"
    assert sent[1] == ("facts.traverse", {"namespace": "ns", "seed_entity": "cart-service"})


HEALTH = {
    "status": "ok",
    "version": "9.8.7",
    "build_commit": "abc1234",
    "llm_provider": "fake",
    "llm_model": "fake-llm",
    "embedding_model": "fake-ngram-1024",
    "embedding_dim_configured": 1024,
    "embedding_dim_probed": 1024,
    "instance": "bench-host-1:4242",
    "instance_label": "iso:1:7790",
}
_LEMMA = {"owned_by": "own_by", "depends_on": "depend_on"}


class _FakeLoom:
    """A Loom server over a mock transport. A stated relation comes back lemmatised, a
    revision replaces the relations, a delete keeps them and an erasure empties the
    namespace. The walk reaches an entity a live relation names at hop 1 and any other
    stated entity at hop 2. `refuse` maps an op to the 503s it answers first, and
    `interrupt` names the namespace whose write stops the run as Ctrl-C does."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.tokens: set[str | None] = set()
        self.refuse: dict[str, int] = {}
        self.interrupt = ""
        self._rows: dict[str, list[dict[str, object]]] = {}
        self._entities: dict[str, list[str]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        if op == "health":
            return httpx.Response(200, json=HEALTH)
        body = json.loads(request.content)
        self.calls.append((op, body))
        self.tokens.add(request.headers.get("authorization"))
        if op in ("memory.set", "memory.set_from_messages") and (
            body["namespace"] == self.interrupt
        ):
            raise KeyboardInterrupt
        if self.refuse.get(op):
            self.refuse[op] -= 1
            return httpx.Response(503, json={"code": "ADMISSION_CONTENDED"})
        return httpx.Response(200, json=self._answer(op, body))

    def _answer(self, op: str, body: dict[str, object]) -> dict[str, object]:
        namespace = str(body.get("namespace") or body.get("memory_id") or body.get("scope_value"))
        rows = self._rows.setdefault(namespace, [])
        if op in ("memory.set", "memory.update_by_id"):
            rows[:] = [_fact(s, _LEMMA[r], o) for s, r, o in body["relations"]]
            self._entities.setdefault(namespace, list(body.get("entities") or []))
            return {"memory_id": namespace}
        if op == "erasure.request":
            rows.clear()
            self._entities.pop(namespace, None)
            return {"status": "completed"}
        if op == "facts.list":
            return {"rows": list(rows)}
        if op == "memory.list":
            return {"entries": [], "truncated": False}
        if op == "facts.traverse":
            linked = {r["object"] for r in rows}
            reached = [e for e in self._entities.get(namespace, []) if e != body["seed_entity"]]
            nodes = [{"entity": e, "hop": 1 if e in linked else 2} for e in reached]
            return {"nodes": sorted(nodes, key=lambda n: n["hop"])}
        if op == "memory.set_from_messages":
            return {"llm_provider": "write-provider", "llm_model": "write-model"}
        return {}


@pytest.fixture
def loom(monkeypatch: pytest.MonkeyPatch) -> _FakeLoom:
    """Every `httpx.Client` the harness opens talks to one fake server, with no waiting. No
    namespace is remembered from another test: a block erases on exit only the names first
    remembered inside it."""
    server, client = _FakeLoom(), httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(server), **kw)
    )
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setattr(lre._bench_namespaces(), "_MINTED", [])
    return server


def _loom_args(**over: object) -> argparse.Namespace:
    args = {
        "loom_url": "http://loom.test",
        "loom_run": "run",
        "loom_org": "default",
        "keep_namespaces": False,
        "settle_s": 0.0,
        "one_namespace": False,
        "limit": 0,
        "repeats": 1,
    }
    return argparse.Namespace(**{**args, **over})


def _multi(count: int) -> list[lre.Note]:
    return [n for n in lre.load_notes(lre.FIXTURE) if n.category == "multi"][:count]


def _erasures(server: _FakeLoom) -> list[dict[str, object]]:
    return [body for op, body in server.calls if op == "erasure.request"]


def test_the_retirement_check_records_each_step_s_verdict_and_the_walk_s_hops(
    loom: _FakeLoom,
) -> None:
    (note,) = _multi(1)
    report = lre.check_retire([note], _loom_args())
    assert list(report) == ["settle_s", "instrument", "check_retire"]
    # The namespace is registered as bench before its first write. The note's last step
    # erases it, and the purging erasure the check sends when it ends names it again.
    (first, registered), (second, wrote) = loom.calls[:2]
    assert (first, second) == ("namespace.register", "memory.set")
    assert registered["namespace"] == wrote["namespace"] == f"run-retire-{note.id}"
    assert [body["scope_type"] for body in _erasures(loom)] == ["namespace", "namespace_list"]
    (entry,) = report["check_retire"]
    assert list(entry)[:2] == ["note", "erasure"] and list(entry)[-1] == "reads"
    verdict = {step: entry[step] for step in lre.RETIRE_STEPS}
    assert verdict == {
        "set": True,
        "revise_at_once": True,
        "revise": True,
        "revise_walk": False,
        "delete": False,
        "delete_walk": False,
        "erase": True,
    }
    dropped, kept = (
        note.text[r.tail.start : r.tail.end] for r in (note.relations[0], note.relations[1])
    )
    assert entry["reads"]["set"]["traverse"] == {dropped: 1, kept: 1}
    assert entry["reads"]["revise"]["traverse"] == {kept: 1, dropped: 2}
    assert entry["revise_walk_hop"] == 2
    assert entry["reads"]["erase"] == {"triples": [], "traverse": {}}


INSTRUMENT = {
    "server_version": "9.8.7",
    "embedding_model": "fake-ngram-1024",
    "embedding_dim": 1024,
    "llm_model": "fake-llm",
    "llm_provider": "fake",
    "build_commit": "abc1234",
}


def test_a_loom_result_names_its_server_s_build_and_never_its_host(loom: _FakeLoom) -> None:
    assert lre.server_instrument(HEALTH) == INSTRUMENT
    assert lre.server_instrument({})["server_version"] == ""

    result = lre.run_arm("loom-extract", [GOLD], _loom_args())
    assert result["instrument"] == INSTRUMENT
    assert result["version"] == "loom write-provider:write-model", "the write's own model"
    report = lre.check_retire(_multi(1), _loom_args(settle_s=0.5))
    assert (report["settle_s"], report["instrument"]) == (0.5, INSTRUMENT)
    for stored in (json.dumps(result), json.dumps(report)):
        assert "instance" not in stored and "bench-host-1" not in stored and "iso:1" not in stored


def test_a_write_the_server_refuses_with_a_5xx_is_retried_and_the_check_goes_on(
    loom: _FakeLoom,
) -> None:
    loom.refuse = {"memory.set": 2, "memory.update_by_id": 1, "memory.delete": 1}
    (entry,) = lre.check_retire(_multi(1), _loom_args())["check_retire"]
    assert (entry["set"], entry["revise"], entry["erase"]) == (True, True, True)
    sent = [op for op, _ in loom.calls]
    writes = ("memory.set", "memory.update_by_id", "memory.delete")
    assert [sent.count(op) for op in writes] == [3, 2, 2]
    assert [body["scope_type"] for body in _erasures(loom)] == ["namespace", "namespace_list"]
    # Three requests a write, no more: a server that keeps refusing ends the check. The
    # erasure on the way out is sent once, after them.
    loom.calls.clear()
    loom.refuse = {"erasure.request": 3}
    with pytest.raises(httpx.HTTPStatusError, match="503"):
        lre.check_retire(_multi(1), _loom_args(loom_run="again"))
    scopes = [body["scope_type"] for body in _erasures(loom)]
    assert scopes == ["namespace", "namespace", "namespace", "namespace_list"]


def test_a_retirement_check_that_fails_or_is_interrupted_erases_the_namespaces_it_registered(
    loom: _FakeLoom,
) -> None:
    first, second = _multi(2)
    loom.interrupt = f"cut-retire-{second.id}"
    with pytest.raises(KeyboardInterrupt):
        lre.check_retire([first, second], _loom_args(loom_run="cut"))
    # The first note's last step erased its namespace. The second was registered and never
    # reached that step: one erasure on the way out names both.
    own, on_exit = _erasures(loom)
    assert (own["scope_type"], own["scope_value"]) == ("namespace", f"cut-retire-{first.id}")
    assert on_exit["scope_type"] == "namespace_list" and on_exit["external"] is False
    assert json.loads(on_exit["scope_value"]) == {
        "namespaces": [f"cut-retire-{first.id}", f"cut-retire-{second.id}"],
    }
    assert loom.calls[-1] == ("erasure.request", on_exit), "after the interrupt"

    # A read is sent once, so a refused one ends the check: its namespace is erased too.
    loom.calls.clear()
    loom.refuse = {"facts.list": 1}
    with pytest.raises(httpx.HTTPStatusError, match="503"):
        lre.check_retire([first], _loom_args(loom_run="fails"))
    (on_exit,) = _erasures(loom)
    assert json.loads(on_exit["scope_value"])["namespaces"] == [f"fails-retire-{first.id}"]


def test_the_retirement_table_prints_every_step_and_how_many_notes_pass_it(
    loom: _FakeLoom,
) -> None:
    results = lre.check_retire(_multi(2), _loom_args())["check_retire"]
    table = lre.render_retire(results).splitlines()
    assert table[0] == (
        "| note | set | revise_at_once | revise | revise_walk | delete | delete_walk | erase |"
    )
    assert table[2] == "| multi-001 | pass | pass | pass | FAIL | FAIL | FAIL | pass |"
    assert table[4] == "| passing | 2/2 | 2/2 | 2/2 | 0/2 | 0/2 | 0/2 | 2/2 |"
    assert table[-1].endswith("hop 2: 2")
    # An erasure still running at the read is not a failed one: its status stands in the cell
    # and the note leaves that step's count.
    results[1] = {**results[1], "erasure": "in_progress", "erase": False}
    table = lre.render_retire(results).splitlines()
    assert table[3].endswith("| FAIL | in_progress |")
    assert table[4].endswith("| 0/2 | 1/1 |")


def test_the_chat_arm_sends_a_credential_only_when_one_is_named_for_its_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str | None] = []

    def model_server(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    monkeypatch.setenv("OPENAI_API_KEY", "provider-key")
    monkeypatch.setenv("CHAT_TOKEN", "endpoint-key")
    for token_env, header in (("", None), ("CHAT_TOKEN", "Bearer endpoint-key")):
        arm = lre.ChatArm("http://model.test/v1", "m", 5, token_env)
        arm._client = httpx.Client(transport=httpx.MockTransport(model_server))
        arm.load()  # the warm-up request
        arm.extract(TEXT)
        assert sent == [header, header]
        sent.clear()


def test_loom_arms_in_one_invocation_write_and_read_namespaces_of_their_own() -> None:
    graph: dict[str, list[dict[str, object]]] = {}
    sent: list[tuple[str, str]] = []
    registered: list[dict[str, object]] = []

    def server(op: str, body: dict[str, object], attempts: int = 1) -> dict[str, object]:
        sent.append((op, str(body["namespace"])))
        if op == "namespace.register":
            registered.append(body)
            return {}
        rows = graph.setdefault(str(body["namespace"]), [])
        if op == "facts.list":
            return {"rows": list(rows)}
        if op == "memory.list":
            return {"entries": [{"memory_key": "k", "entities": ["cart-service"]}]}
        rows.append(_fact("cart-service", "depend_on", "ledger-db"))
        return {"llm_provider": "fake", "llm_model": "fake"}

    depends = lre.Relation(CART, "depends_on", LEDGER)
    spans = types.SimpleNamespace(
        extract=lambda text: lre.Extraction(list(OWNED.entities), [depends])
    )
    arms = [
        lre.LoomExtractArm([OWNED], "http://loom.test", "run"),
        lre.LoomStatedArm([OWNED], "http://loom.test", "run", spans),
    ]
    for arm in arms:
        arm._post = server
        assert arm.extract(OWNED.text).relations == [depends]
    assert arms[0].extra["loom_entities"] == {"n": {"cart-service": ""}}
    assert sorted(graph) == ["run-loom-extract-n", "run-loom-stated-n"]
    assert [len(rows) for rows in graph.values()] == [1, 1]
    # Each namespace is registered as a bench namespace before the arm's first write to it.
    # loom-extract also reads the entities of the memories it wrote.
    assert sent == [
        ("namespace.register", "run-loom-extract-n"),
        ("memory.set_from_messages", "run-loom-extract-n"),
        ("facts.list", "run-loom-extract-n"),
        ("memory.list", "run-loom-extract-n"),
        ("namespace.register", "run-loom-stated-n"),
        ("memory.set", "run-loom-stated-n"),
        ("facts.list", "run-loom-stated-n"),
    ]
    for body in registered:
        assert (body["org"], body["kind"], body["traffic_class"]) == ("default", "bench", "bench")
        assert "capture_generation_io" not in body, "the arm asks no question"


def test_a_loom_arm_erases_the_namespaces_it_registered_when_it_ends_or_is_interrupted(
    loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_API_KEY", "bench-key")
    notes = [GOLD, lre.Note("m", "plain", OWNED.text, OWNED.entities, ())]

    result = lre.run_arm("loom-extract", notes, _loom_args(loom_run="ends", loom_org="acme"))
    assert result["coverage"] == 1.0
    assert loom.tokens == {"Bearer bench-key"}
    assert {body["org"] for _, body in loom.calls} == {"acme"}
    (erasure,) = _erasures(loom)
    assert erasure["scope_type"] == "namespace_list" and erasure["external"] is False
    assert json.loads(erasure["scope_value"]) == {
        "namespaces": ["ends-loom-extract-n", "ends-loom-extract-m"],
    }
    assert loom.calls[-1] == ("erasure.request", erasure), "after the last note"

    loom.calls.clear()
    loom.interrupt = "stops-loom-extract-m"
    with pytest.raises(KeyboardInterrupt):
        lre.run_arm("loom-extract", notes, _loom_args(loom_run="stops"))
    (erasure,) = _erasures(loom)
    assert json.loads(erasure["scope_value"])["namespaces"] == [
        "stops-loom-extract-n",
        "stops-loom-extract-m",
    ]


def test_keep_namespaces_registers_a_loom_arm_s_namespaces_to_stay_and_erases_none(
    loom: _FakeLoom,
) -> None:
    lre.run_arm("loom-extract", [GOLD], _loom_args(loom_run="kept", keep_namespaces=True))
    (registered,) = [body for op, body in loom.calls if op == "namespace.register"]
    assert (registered["kind"], registered["traffic_class"]) == ("memory", "bench")
    assert _erasures(loom) == []


def test_each_arm_s_process_is_given_the_org_and_whether_to_keep_its_namespaces() -> None:
    args = _loom_args(
        dataset=lre.FIXTURE,
        span_model="m",
        threshold=0.5,
        chat_base_url="http://model.test/v1",
        chat_model="",
        chat_timeout_s=1.0,
        chat_token_env="",
        loom_org="acme",
    )
    argv = lre._child_argv("loom-extract", "result.json", args)
    assert argv[argv.index("--loom-org") + 1] == "acme" and "--keep-namespaces" not in argv
    assert argv[argv.index("--limit") + 1] == "0" and "--one-namespace" not in argv
    args.limit, args.one_namespace = 12, True
    argv = lre._child_argv("loom-extract", "result.json", args)
    assert argv[argv.index("--limit") + 1] == "12" and "--one-namespace" in argv
    args.keep_namespaces = True
    assert lre._child_argv("loom-extract", "result.json", args)[-1] == "--keep-namespaces"


def test_a_run_file_names_its_dataset_by_its_path_in_the_repository(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lre, "run_arms", lambda names, args, done_so_far=None: [])
    monkeypatch.chdir(tmp_path)  # wherever the run starts from
    out, outside = tmp_path / "run.json", tmp_path / "notes.jsonl"

    def named(*argv: str) -> str:
        monkeypatch.setattr(sys, "argv", ["lre", "--out", str(out), *argv])
        assert lre.main() == 0
        return json.loads(out.read_text())["dataset"]

    # The default is an absolute path, under the directory the repository is checked out in.
    assert named() == "bench/fixtures/service_notes.jsonl"
    sample = lre.FIXTURE.parents[1] / "out" / "sample60.jsonl"
    assert named("--dataset", str(sample)) == "bench/out/sample60.jsonl"
    assert named("--dataset", str(outside)) == str(outside), "outside the repository: as given"


def _stored_chat_arm(notes: list[lre.Note], replies: list[str]) -> dict[str, object]:
    """A chat arm's result as a run stores it, with scores that say the parser read nothing."""
    stale = lre.quality_fields(notes, [None] * len(notes))
    return {
        "arm": "chat",
        "available": True,
        "version": "m",
        **stale,
        "skipped": [f"{n.id}: stale" for n in notes],
        "notes_per_s": 0.5,
        "cold_start_s": 3.0,
        "cpu_s_per_note": None,
        "peak_rss_mb": None,
        "chat_replies": replies,
    }


def test_a_rescore_recomputes_what_the_stored_replies_decide_and_keeps_what_was_measured() -> None:
    answer = json.dumps(
        {
            "entities": [
                {"text": "checkout-api", "type": "service"},
                {"text": "ledger-db", "type": "datastore"},
            ],
            "relations": [{"head": "checkout-api", "type": "depends_on", "tail": "ledger-db"}],
        }
    )
    notes = [lre.Note(i, "plain", GOLD.text, GOLD.entities, GOLD.relations) for i in "nmo"]
    stored = _stored_chat_arm(notes, [answer, "no object here", UNLISTED_TAIL])
    report = {"dataset": "d", "hardware": {"cpus": 8}, "arms": [stored]}
    rescored, copied = lre.rescore(report, notes)
    assert copied == [] and rescored["dataset"] == "d" and rescored["hardware"] == {"cpus": 8}
    (arm,) = rescored["arms"]
    scores = (arm["coverage"], arm["relation_precision"], arm["relation_recall"])
    assert scores == (0.6667, 1.0, 0.3333)
    assert arm["skipped"] == ["m: ValueError: substring not found"]
    assert arm["untyped_endpoint_relations"] == 1
    measured = ("version", "notes_per_s", "cold_start_s", "cpu_s_per_note", "peak_rss_mb")
    assert {k: arm[k] for k in measured} == {k: stored[k] for k in measured}
    assert arm["chat_replies"] == stored["chat_replies"]
    assert list(arm)[: len(stored)] == list(stored), "stored fields keep their place"
    assert lre.rescore(rescored, notes) == (rescored, [])


@pytest.mark.parametrize("run", ["chat", "loom_extract"])
def test_a_committed_run_file_agrees_with_what_its_stored_output_scores(run: str) -> None:
    report = json.loads(_committed(run).read_text())
    rescored, copied = lre.rescore(report, lre.load_notes(lre.FIXTURE))
    assert copied == []
    for stored, arm in zip(report["arms"], rescored["arms"], strict=True):
        assert {k: arm[k] for k in stored} == stored
        assert arm["relation_recall"] is not None and arm["notes"] == stored["notes"]


def test_the_committed_retirement_file_agrees_with_what_its_reads_judge() -> None:
    report = json.loads(_committed("retire").read_text())
    rescored, copied = lre.rescore(report, lre.load_notes(lre.FIXTURE))
    assert copied == [] and rescored["settle_s"] == report["settle_s"]
    assert len(rescored["check_retire"]) == len(report["check_retire"]) > 0
    for stored, entry in zip(report["check_retire"], rescored["check_retire"], strict=True):
        assert {k: entry[k] for k in stored} == stored
        assert set(lre.RETIRE_STEPS) <= set(entry)
        assert entry["delete"] == (not entry["reads"]["delete"]["triples"])
        assert entry["delete_walk"] == (not entry["reads"]["delete"]["traverse"])


def test_an_arm_that_cannot_be_rescored_is_copied_unchanged_and_named() -> None:
    notes = lre.load_notes(lre.FIXTURE)
    stated = json.loads(_committed("loom_stated").read_text())
    rescored, copied = lre.rescore(stated, notes)
    assert rescored == stated
    assert len(copied) == 1 and copied[0].startswith("loom-stated: ")
    assert "typed entities" in copied[0]

    spans = json.loads(_committed("gliner2_large_run1").read_text())
    down = {"arm": "chat", "available": False, "reason": "no --chat-model", "coverage": 0.0}
    short = _stored_chat_arm([GOLD], [])
    report = {**spans, "arms": [*spans["arms"], down, short]}
    rescored, copied = lre.rescore(report, [GOLD])
    assert rescored == report
    assert [line.split(": ", 1)[0] for line in copied] == ["spans", "chat", "chat"]
    assert "0 stored replies for the 1 notes" in copied[2]


def test_rescore_writes_the_file_it_is_given_and_names_what_it_copied(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(source: str) -> tuple[dict[str, object], str]:
        out = tmp_path / f"{source}.json"
        argv = ["lre", "--rescore", str(_committed(source)), "--out", str(out)]
        monkeypatch.setattr(sys, "argv", argv)
        assert lre.main() == 0
        return json.loads(out.read_text()), capsys.readouterr().out

    notes = lre.load_notes(lre.FIXTURE)
    for source in ("chat", "loom_stated", "retire"):
        written, printed = run(source)
        expected, copied = lre.rescore(json.loads(_committed(source).read_text()), notes)
        assert written == expected
        assert ("copied unchanged: loom-stated: " in printed) == bool(copied)
        assert ("| passing |" in printed) == (source == "retire")
    stored = _committed("loom_stated").read_text()
    assert (tmp_path / "loom_stated.json").read_text() == stored, "the run's own layout"


def test_a_committed_run_file_rescores_against_the_sample_it_names(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The loom-extract file names a sample docs/benchmarks/results.md writes under bench/out,
    # which a checkout does not hold: the rescore names it, then reads it once written.
    monkeypatch.setattr(lre, "ROOT", tmp_path)
    source, out = _committed("loom_extract"), tmp_path / "rescored.json"
    monkeypatch.setattr(sys, "argv", ["lre", "--rescore", str(source), "--out", str(out)])
    with pytest.raises(SystemExit, match="bench/out/sample60.jsonl, which is not here"):
        lre.main()
    seen: Counter[str] = Counter()
    sample = []
    for line in lre.FIXTURE.read_text().splitlines():  # the recipe in results.md
        category = json.loads(line)["id"].rsplit("-", 1)[0]
        seen[category] += 1
        if seen[category] <= 10:
            sample.append(line)
    (tmp_path / "bench" / "out").mkdir(parents=True)
    (tmp_path / "bench" / "out" / "sample60.jsonl").write_text("\n".join(sample) + "\n")
    assert lre.main() == 0
    stored = json.loads(source.read_text())
    expected, copied = lre.rescore(stored, lre.load_notes(tmp_path / "bench/out/sample60.jsonl"))
    assert json.loads(out.read_text()) == expected and not copied
    assert "copied unchanged" not in capsys.readouterr().out
    # The docs write the sample before the rescore that reads it.
    recipe = (lre.FIXTURE.parents[2] / "docs" / "benchmarks" / "results.md").read_text()
    assert recipe.index("> bench/out/sample60.jsonl") < recipe.index(
        "--rescore bench/results/local_relation_extraction_loom_extract.json"
    )


# --------------------------------------------------------------------------- typed corpus


def test_the_committed_typed_fixture_is_what_the_templates_generate() -> None:
    generated = [lre.note_to_json(n) for n in lre.generate_typed()]
    committed = [json.loads(line) for line in lre.TYPED_FIXTURE.read_text().splitlines()]
    assert committed == generated
    assert [lre.note_to_json(n) for n in lre.load_notes(lre.TYPED_FIXTURE)] == committed


def test_the_typed_corpus_is_the_corpus_with_a_distractor_in_every_other_note() -> None:
    base, typed = lre.generate(), lre.load_notes(lre.TYPED_FIXTURE)
    assert len(typed) == 240 + 80
    clause_of = {value: template for template, values in lre._DISTRACTORS for value in values}
    for i, (old, new) in enumerate(zip(base, typed, strict=False)):
        kept = (new.id, new.entities, new.relations, new.denied)
        assert kept == (old.id, old.entities, old.relations, old.denied)
        assert new.text.startswith(old.text) and not new.cue_free
        if i % 2 == 0:
            assert new.text == old.text and not new.untyped
            continue
        (span,) = new.untyped
        value = new.text[span.start : span.end]
        assert new.text == f"{old.text} {clause_of[value].replace('{u}', value)}"
    distracted = [n for n in typed if n.untyped]
    assert len(distracted) == 120
    clauses = {clause_of[n.text[u.start : u.end]] for n in distracted for u in n.untyped}
    assert len(clauses) == len(lre._DISTRACTORS), "a region, a ticket, a date and a version"


def test_the_typed_corpus_holds_20_cue_free_notes_of_each_kind_from_their_pools() -> None:
    typed = lre.load_notes(lre.TYPED_FIXTURE)
    cue_free = [n for n in typed if n.category == lre.CUE_FREE]
    assert [n.id for n in typed[240:]] == [n.id for n in cue_free]
    by_kind: dict[str, list[lre.Note]] = {}
    for note in cue_free:
        by_kind.setdefault(note.id.split("-")[1], []).append(note)
    kinds = ("datastore", "person", "team", "polysemous")
    assert {k: len(v) for k, v in by_kind.items()} == dict.fromkeys(kinds, 20)
    pools = {
        "datastore": (lre._ONE_WORD_DATASTORES, {"datastore"}),
        "person": (lre._ONE_NAME_PEOPLE, {"person"}),
        "team": (lre._WORDLESS_TEAMS, {"team"}),
        "polysemous": (lre._POLYSEMOUS, {"service", "team", "datastore"}),
    }
    for kind, notes in by_kind.items():
        names, types = pools[kind]
        used = set()
        for note in notes:
            (span,) = note.cue_free
            assert span in note.entities and not note.untyped
            assert note.text[span.start : span.end].lower() in {n.lower() for n in names}
            assert note.relations and all(lre.signature_allows(r) for r in note.relations)
            used.add(span.type)
        assert used == types, kind
    spans = {n.text[e.start : e.end].lower() for n in cue_free for e in n.cue_free}
    assert not spans & {"billing", "identity", "search"}
    assert len({n.text for n in typed}) == len(typed)
    assert {n.category for n in lre.spread(typed, 14)} == {*lre.CATEGORIES, lre.CUE_FREE}


def test_the_suffix_rule_types_every_corpus_span_and_on_canonical_text_loses_the_persons() -> None:
    canon = lre._graph_quality().canonical_entity_text
    notes = lre.load_notes(lre.FIXTURE)
    spans = [(n.text[e.start : e.end], e.type) for n in notes for e in n.entities]
    assert len(spans) == 533
    assert sum(lre.suffix_type(text) == kind for text, kind in spans) == 533
    lost = [kind for text, kind in spans if lre.suffix_type(canon(text), True) != kind]
    assert len(lost) == 40 and set(lost) == {"person"}
    # No cue: a one-word datastore, a one-name person and a team without the word are
    # services, and so are a region, a ticket and a date; a version is an identifier.
    for text in ("ledger", "Ines", "Payments", "us-east-1", "OPS-4411", "2026-03-02"):
        assert lre.suffix_type(text) == "service", text
    assert lre.suffix_type("v2.3.1") == ""


def _stored_verb(raw: str) -> str:
    """A verb as the triple writer stores it."""
    from server.memory.domain.graph_quality import canonical_relation
    from server.memory.domain.search_text import canonicalize_verb

    return canonical_relation(canonicalize_verb(raw)).verb


def test_the_typed_arm_s_verbs_are_the_declared_relations_as_the_triple_writer_stores_them() -> (
    None
):
    assert tuple(_stored_verb(r) for r in lre.RELATION_TYPES) == lre.ONTOLOGY_VERBS
    entries = [entry["args"] for entry in lre.ONTOLOGY]
    assert [e["name"] for e in entries if e["kind"] == "entity_type"] == list(lre.ENTITY_TYPES)
    assert all(e["status"] == "accepted" for e in entries)
    assert all(e["description"].endswith(".") for e in entries if e["kind"] == "entity_type")


def test_a_stored_verb_of_each_reversed_wording_is_read_reversed() -> None:
    reversed_wordings = ("owns", "maintains", "owner_of", "is_the_owner_of", "backs")
    dependency = ("is_a_dependency_of", "is_dependency_of", "is_called_by")
    assert {_stored_verb(w) for w in (*reversed_wordings, *dependency)} <= lre.reversed_verbs()
    forward = ("is_owned_by", "belongs_to", "depends_on", "writes_to", "needs", "calls")
    assert not {_stored_verb(w) for w in forward} & lre.reversed_verbs()


TYPED_NOTE = lre.Note(
    "t",
    lre.CUE_FREE,
    "Payments owns checkout-api. Its current release is v2.3.1.",
    (E(0, 8, "team"), E(14, 26, "service")),
    (lre.Relation(E(14, 26, "service"), "owned_by", E(0, 8, "team")),),
    untyped=(E(51, 57, "untyped"),),
    cue_free=(E(0, 8, "team"),),
)


def test_entities_are_scored_by_canonical_name_and_null_precision_over_the_unlabelled() -> None:
    labels = lre.labels_of([TYPED_NOTE])
    assert labels.types == {"payment": "team", "checkout-api": "service"}
    assert labels.cue_free == {"payment"} and labels.untyped == {"v2.3.1"}
    assert labels.raw["payment"] == "Payments"
    got = {"payment": "team", "checkout-api": "datastore", "v2.3.1": "", "release": "service"}
    triples = [["payment", "own", "checkout-api"], ["checkout-api", "call", "release"]]
    c = lre.typed_counts(labels, got, triples)
    assert {k: v for k, v in c.items() if v} == {
        "cue_free_tp": 1,
        "cued_fn": 1,
        "cued_fp": 1,  # checkout-api typed wrong; `release` counts only as not left untyped
        "span_tp": 2,
        "span_fp": 1,  # `release`; the distractor is neither right nor wrong as a span
        "read_back": 4,
        "null_total": 2,
        "null_left": 1,
        "distractor_total": 1,
        "distractor_left": 1,
        "relation_tp": 1,
        "relation_fp": 1,
        "edge_tp": 1,  # `call` to `release`, no typed label, is outside the edge test
    }
    m = lre.typed_metrics(c)
    assert (m["cue_free_f1"], m["cued_precision"], m["cued_recall"]) == (1.0, 0.0, 0.0)
    assert (m["all_precision"], m["all_recall"], m["all_f1"]) == (0.5, 0.5, 0.5)
    assert (m["null_precision"], m["span_precision"], m["span_recall"]) == (0.5, 0.6667, 1.0)
    assert (m["distractor_null_precision"], m["unmatched_share"]) == (1.0, 0.25)
    assert (m["relation_precision"], m["relation_recall"]) == (0.5, 1.0)
    assert (m["edge_precision"], m["edge_recall"]) == (1.0, 1.0)
    # The shape baseline types identifiers only, with kinds of its own: none of the 4 types,
    # and the version it names `version` is not left untyped.
    shape = {e: lre.BASELINES["shape"][1](e, labels) for e in got}
    assert shape["v2.3.1"] == "version"
    m = lre.typed_metrics(lre.typed_counts(labels, shape, triples))
    assert (m["all_f1"], m["null_precision"], m["distractor_null_precision"]) == (0.0, 0.5, 0.0)
    assert lre.BASELINES["suffix"][1]("payment", labels) == "service", "read on `Payments`"


def test_a_name_spelled_with_underscores_or_spaces_matches_its_label() -> None:
    team, service = E(4, 17, "team"), E(23, 35, "service")
    text = "The payments team owns cart-service."
    note = _note(text, [team, service], [lre.Relation(service, "owned_by", team)])
    labels = lre.labels_of([note])
    assert set(labels.types) == {"payments-team", "cart-service"}
    got = {"payments_team": "", "cart service": "", "cart-service": "service", "invoice": ""}
    c = lre.typed_counts(labels, got, [["payments_team", "own", "cart_service"]])
    # `cart service` and `cart-service` are one entity, typed as one of them is.
    assert (c["span_tp"], c["span_fn"], c["cued_tp"], c["read_back"]) == (2, 0, 1, 3)
    assert (c["relation_tp"], c["edge_tp"], c["span_fp"]) == (1, 1, 1)
    assert lre.typed_metrics(c)["unmatched_share"] == 0.3333, "`invoice` matches no label"


def test_the_edge_test_reads_every_verb_in_the_labelled_direction() -> None:
    note = lre.Note(
        "e",
        lre.CUE_FREE,
        "checkout-api writes every invoice to ledger; payments owns checkout-api.",
        (E(0, 12, "service"), E(37, 43, "datastore"), E(45, 53, "team")),
        (
            lre.Relation(E(0, 12, "service"), "depends_on", E(37, 43, "datastore")),
            lre.Relation(E(0, 12, "service"), "owned_by", E(45, 53, "team")),
        ),
    )
    labels = lre.labels_of([note])
    # The untyped arm keeps the note's verbs, the typed arm the declared ones: the same edges.
    kept = [["checkout-api", "write_to", "ledger"], ["payment", "own", "checkout-api"]]
    declared = [["checkout-api", "depend_on", "ledger"], ["checkout-api", "own_by", "payment"]]
    untyped, typed = (lre.typed_counts(labels, {}, t) for t in (kept, declared))
    assert (untyped["edge_tp"], typed["edge_tp"]) == (2, 2)
    assert (untyped["relation_tp"], typed["relation_tp"]) == (1, 2), "the declared verbs differ"
    # An edge read against the labelled direction is wrong whatever its verb.
    flipped = lre.typed_counts(labels, {}, [["ledger", "write_to", "checkout-api"]])
    assert (flipped["edge_tp"], flipped["edge_fp"], flipped["edge_fn"]) == (0, 1, 2)
    # A denial or an undeclared relation stored faithfully is no wrong edge: only its verb
    # tells it from one, so its pair is left out; a pair the note does not relate is wrong.
    corpus = lre.load_notes(lre.FIXTURE)
    denied = next(n for n in corpus if n.negation == "no longer depends")
    shared = next(n for n in corpus if n.text.endswith("share a dashboard."))
    for note, verb in ((denied, "no_longer_depend_on"), (shared, "share_dashboard_with")):
        head, tail = (note.text[e.start : e.end] for e in note.entities[:2])
        c = lre.typed_counts(lre.labels_of([note]), {}, [[head, verb, tail]])
        assert (c["edge_fp"], c["edge_fn"]) == (0, 0), note.text
    invented = lre.typed_counts(lre.labels_of([OWNED]), {}, [["ledger-db", "own_by", "cart"]])
    assert invented["edge_fp"] == 0, "`cart` is no typed label"
    invented = lre.typed_counts(lre.labels_of([OWNED]), {}, [["ledger-db", "use", "cart-service"]])
    assert invented["edge_fp"] == 1, "its labels relate the two in no way"


def test_a_declared_verb_on_a_denied_or_undeclared_pair_is_a_wrong_edge_for_either_arm() -> None:
    corpus = lre.load_notes(lre.TYPED_FIXTURE)
    denied = next(n for n in corpus if n.negation == "no longer depends")
    shared = next(n for n in corpus if n.text.endswith("share a dashboard."))
    for note in (denied, shared):
        labels = lre.labels_of([note])
        head, tail = (note.text[e.start : e.end] for e in note.entities[:2])
        # The untyped arm reads no type, the typed arm types both: one count of the edge.
        untyped = lre.typed_counts(labels, {}, [[head, "depend_on", tail]])
        typed_as = {lre.name_key(head): "service", lre.name_key(tail): "service"}
        typed = lre.typed_counts(labels, typed_as, [[head, "depend_on", tail]])
        edge = ("edge_tp", "edge_fp", "edge_fn")
        assert [untyped[k] for k in edge] == [typed[k] for k in edge] == [0, 1, 0], note.text
        # A declared verb read reversed is the same wrong edge.
        backed = lre.typed_counts(labels, {}, [[tail, "back", head]])
        assert backed["edge_fp"] == 1, note.text
    # Any verb that states a declared relation counts, in either direction: an untyped arm
    # that drops the "not" of "The <team> is not the owner of <service>." stores the
    # team as the owner, as the typed arm's `own_by` does.
    not_owner = next(n for n in corpus if n.negation == "is not the owner")
    labels = lre.labels_of([not_owner])
    team, service = (not_owner.text[e.start : e.end] for e in not_owner.entities)
    for triple in ([team, "the_owner_of", service], [service, "own_by", team]):
        assert lre.typed_counts(labels, {}, [triple])["edge_fp"] == 1, triple
    for verb in ("belong_to", "write_to", "need"):
        assert lre.typed_counts(labels, {}, [[service, verb, team]])["edge_fp"] == 1, verb
    assert lre.typed_counts(labels, {}, [[team, "not_the_owner_of", service]])["edge_fp"] == 0


def test_one_namespace_scores_a_polysemous_name_against_the_type_most_spans_carry() -> None:
    def note(text: str, span: lre.Entity, cue_free: bool) -> lre.Note:
        return lre.Note("x", lre.CUE_FREE, text, (span,), (), cue_free=(span,) if cue_free else ())

    notes = [
        note("Cart-service calls atlas.", E(19, 24, "service"), True),
        note("Atlas depends on ledger-db.", E(0, 5, "service"), False),
        note("Atlas owns cart-service.", E(0, 5, "team"), True),
    ]
    labels = lre.labels_of(notes)
    assert labels.types == {"atlas": "service"} and labels.cue_free == {"atlas"}


def _pooled(
    cue_free_wrong: int = 0,
    null_left: int = 1,
    cued_wrong: int = 0,
    edges_missed: int = 0,
    aa_edges_missed: int = 0,
    suffix_right: int = 0,
    aa_cue_free_wrong: int = 0,
    spans_missed: int = 0,
    n: int = 40,
) -> dict[str, dict[str, Counter]]:
    """Per-note counts of `n` notes: loom-typed types every cue-free entity right but the
    first `cue_free_wrong`, every cued one but the first `cued_wrong`, finds every edge
    but the first `edges_missed` and both spans but on the first `spans_missed`; the
    suffix rule types the first `suffix_right` cue-free entities right and no other; the
    A/A partner is loom-typed again, missing the last `aa_edges_missed` edges and typing
    `aa_cue_free_wrong` more cue-free entities wrong."""
    wrong = Counter(cue_free_fn=1, cue_free_fp=1)

    def counts(i: int, cf_wrong: int, missed: set[int]) -> Counter:
        return (wrong if i < cf_wrong else Counter(cue_free_tp=1)) + Counter(
            cued_tp=int(i >= cued_wrong),
            cued_fn=int(i < cued_wrong),
            cued_fp=int(i < cued_wrong),
            span_tp=2 - int(i < spans_missed),
            span_fn=int(i < spans_missed),
            relation_tp=1,
            edge_tp=int(i not in missed),
            edge_fn=int(i in missed),
            null_total=1,
            null_left=null_left,
        )

    ids = [f"n{i}" for i in range(n)]
    typed = {k: counts(i, cue_free_wrong, set(range(edges_missed))) for i, k in enumerate(ids)}
    partner = set(range(n - aa_edges_missed, n)) | set(range(edges_missed))
    aa_wrong = cue_free_wrong + aa_cue_free_wrong
    right = counts(n, 0, set())
    return {
        "loom-typed": typed,
        "loom-typed-aa": {k: counts(i, aa_wrong, partner) for i, k in enumerate(ids)},
        "suffix": {
            k: right if i < suffix_right else right + wrong - Counter(cue_free_tp=1)
            for i, k in enumerate(ids)
        },
        "loom-extract": {k: Counter(span_tp=2, relation_tp=1, edge_tp=1) for k in ids},
    }


def test_the_decision_rule_ships_only_when_every_criterion_clears_its_bound() -> None:
    decision = lre.decide(_pooled(), resamples=200)
    assert [decision[k]["pass"] for k in "abcd"] == [True] * 4 and decision["ship"] is True
    assert decision["a"]["cue_free_f1"] == {"mean": 1.0, "lb": 1.0, "ub": 1.0, "clusters": 40}
    assert decision["a"]["aa_band"] == 0.0
    assert decision["d"]["edge_margin"] == decision["d"]["span_margin"] == 0.02
    # A typer right on a quarter of the cue-free entities: even the upper bound is under 0.6.
    quarter = lre.decide(_pooled(cue_free_wrong=30), resamples=200)
    assert quarter["a"]["cue_free_f1"]["ub"] < lre.CUE_FREE_FLOOR
    assert (quarter["a"]["pass"], quarter["ship"]) == (False, False)
    typing_dates = lre.decide(_pooled(null_left=0), resamples=200)
    assert (typing_dates["c"]["pass"], typing_dates["ship"]) == (False, False)
    # Without the A/A pair (d)'s margin is unknown: (d) is unresolved, not passed. (a)
    # reads its gain alone.
    no_aa = {k: v for k, v in _pooled().items() if k != "loom-typed-aa"}
    decision = lre.decide(no_aa, resamples=200)
    assert (decision["a"]["pass"], decision["d"]["pass"], decision["ship"]) == (True, None, None)


def test_an_interval_across_a_threshold_is_unresolved_not_a_failure() -> None:
    # Right on half the cue-free entities: F1 0.5, whose interval reaches past 0.6.
    half = lre.decide(_pooled(cue_free_wrong=20), resamples=1000)
    own = half["a"]["cue_free_f1"]
    assert own["lb"] < lre.CUE_FREE_FLOOR < own["ub"] and half["a"]["pass"] is None
    # Its all-entity F1 of 0.75 has an upper bound under 0.85: that failure decides.
    assert (half["b"]["pass"], half["ship"]) == (False, False)
    # A tie with the suffix rule shows no gain, and no loss either.
    tie = lre.decide(_pooled(suffix_right=40), resamples=200)
    assert tie["a"]["minus_suffix"] == {"mean": 0.0, "lb": 0.0, "ub": 0.0, "clusters": 40}
    assert (tie["a"]["pass"], tie["ship"]) == (None, None)
    # 8 of 40 cued entities typed wrong: all-entity F1 0.9 clears 0.85, its bound does not.
    decision = lre.decide(_pooled(cued_wrong=8), resamples=500)
    every = decision["b"]["all_f1"]
    assert every["mean"] == 0.9 >= lre.ALL_F1_FLOOR > every["lb"]
    assert (decision["b"]["pass"], decision["ship"]) == (None, None)
    assert lre.decide(_pooled(cued_wrong=6), resamples=500)["b"]["pass"] is True
    # 2 of 40 unlabelled entities typed: null precision 0.95 clears 0.9, its bound does not.
    pooled = _pooled()
    pooled["loom-typed"] = {
        k: c - Counter(null_left=1) if i < 2 else c
        for i, (k, c) in enumerate(pooled["loom-typed"].items())
    }
    null = lre.decide(pooled, resamples=500)["c"]
    assert null["null_precision"]["mean"] == 0.95 > lre.NULL_PRECISION_FLOOR
    assert null["null_precision"]["lb"] < lre.NULL_PRECISION_FLOOR and null["pass"] is None


def test_a_reads_its_gain_above_0_and_reports_the_a_a_band_beside_it() -> None:
    # The suffix rule is right on 30 of 40 cue-free entities: a gain of 0.25. The A/A
    # partner types 10 more cue-free entities wrong: its band is wider than the gain's
    # lower bound, which still clears 0.
    noisy = lre.decide(_pooled(suffix_right=30, aa_cue_free_wrong=10), resamples=1000)["a"]
    assert noisy["aa_band"] > noisy["minus_suffix"]["lb"] > 0 and noisy["pass"] is True


def test_d_is_non_inferiority_within_its_margin() -> None:
    # Spans lost on 20 of 40 notes: the upper bound is below minus the margin.
    lost = lre.decide(_pooled(spans_missed=20), resamples=500)["d"]
    assert lost["span_minus_untyped"]["ub"] < -lost["span_margin"] and lost["pass"] is False
    # An equivalent arm trades one edge for one over 400 notes: a difference of 0 whose
    # narrow interval dips under 0, which the A/A band of 0 alone would fail.
    pooled = _pooled(edges_missed=1, n=400)
    pooled["loom-extract"]["n1"] = Counter(span_tp=2, relation_tp=1, edge_fn=1)
    d = lre.decide(pooled, resamples=1000)["d"]
    edge = d["edge_minus_untyped"]
    assert edge["mean"] == 0.0 and d["edge_aa_band"] == 0.0 > edge["lb"] >= -d["edge_margin"]
    assert d["pass"] is True
    # One edge lost, and the A/A pair differ by 3: a band wider than 0.02 sets the margin.
    noisy = lre.decide(_pooled(edges_missed=1, aa_edges_missed=3), resamples=500)["d"]
    assert noisy["edge_margin"] == noisy["edge_aa_band"] > lre.NON_INFERIORITY_MARGIN
    assert -noisy["edge_margin"] <= noisy["edge_minus_untyped"]["lb"] < 0
    assert noisy["pass"] is True


def test_a_criterion_with_no_counts_in_an_arm_is_unresolved_not_zero() -> None:
    # No note holds a cue-free label: cue-free F1 is 0/0 in every arm.
    pooled = {
        arm: {
            k: Counter({key: v for key, v in c.items() if not key.startswith("cue_free")})
            for k, c in per_note.items()
        }
        for arm, per_note in _pooled().items()
    }
    decision = lre.decide(pooled, resamples=200)
    a = decision["a"]
    assert (a["pass"], a["cue_free_f1"], a["minus_suffix"], a["aa_band"]) == (None,) * 4
    assert [decision[k]["pass"] for k in "bcd"] == [True] * 3 and decision["ship"] is None


def test_a_and_d_read_their_bounds_not_their_means() -> None:
    # The suffix rule misses 2 of 40 cue-free entities: a gain of 0.05 whose lower bound
    # is 0.
    gain = lre.decide(_pooled(suffix_right=38), resamples=1000)["a"]
    assert gain["minus_suffix"]["mean"] > 0 == gain["minus_suffix"]["lb"]
    assert gain["cue_free_f1"]["lb"] >= lre.CUE_FREE_FLOOR and gain["pass"] is None
    # 15 of 40 cue-free entities typed wrong: F1 0.625 clears 0.6, its lower bound does not.
    own = lre.decide(_pooled(cue_free_wrong=15), resamples=1000)["a"]
    assert own["cue_free_f1"]["mean"] >= lre.CUE_FREE_FLOOR > own["cue_free_f1"]["lb"]
    assert own["minus_suffix"]["lb"] > 0 and own["pass"] is None
    # Each arm loses 2 edges, or 2 spans, the other finds: the difference is 0 on average
    # and its lower bound under minus the margin.
    missed = {
        "edge": ({"edges_missed": 2}, Counter(span_tp=2, relation_tp=1, edge_fn=1)),
        "span": ({"spans_missed": 2}, Counter(span_tp=1, span_fn=1, relation_tp=1, edge_tp=1)),
    }
    for metric, (typed_misses, untyped_miss) in missed.items():
        pooled = _pooled(**typed_misses)
        pooled["loom-extract"] |= {"n2": untyped_miss, "n3": untyped_miss}
        d = lre.decide(pooled, resamples=1000)["d"]
        diff, margin = d[f"{metric}_minus_untyped"], d[f"{metric}_margin"]
        assert diff["mean"] == 0.0 >= -margin > diff["lb"], metric
        assert d["pass"] is None, metric


def test_the_declared_verbs_are_reported_beside_d_and_decide_nothing() -> None:
    pooled = _pooled()
    # The typed arm states no declared verb the untyped arm does, on the same edges.
    pooled["loom-typed"] = {
        n: c - Counter(relation_tp=1) + Counter(relation_fn=1)
        for n, c in pooled["loom-typed"].items()
    }
    decision = lre.decide(pooled, resamples=200)
    assert decision["declared_verb_f1_minus_untyped"]["mean"] == -1.0
    assert (decision["d"]["pass"], decision["ship"]) == (True, True)


def test_cue_free_notes_cluster_by_their_name_whatever_its_sense() -> None:
    notes = lre.load_notes(lre.TYPED_FIXTURE)
    clusters = lre.note_clusters(notes)
    # A cued note is in its first labelled entity's cluster; a note that labels none is its
    # own. The clusters are the distinct names.
    plain = next(n for n in notes if n.id == "plain-001")
    head = plain.entities[0]
    assert clusters["plain-001"] == f"name:{lre.name_key(plain.text[head.start : head.end])}"
    cued = [n for n in notes if n.entities and not n.cue_free]
    firsts = {lre.name_key(n.text[n.entities[0].start : n.entities[0].end]) for n in cued}
    unnamed = [n.id for n in notes if not n.entities]
    assert len(firsts) == 47 and [clusters[i] for i in unnamed] == unnamed
    cue_free = [n for n in notes if n.category == lre.CUE_FREE]
    pools = (lre._ONE_WORD_DATASTORES, lre._ONE_NAME_PEOPLE, lre._WORDLESS_TEAMS, lre._POLYSEMOUS)
    names = {f"name:{lre.name_key(name)}" for pool in pools for name in pool}
    assert {clusters[n.id] for n in cue_free} == names
    assert len(set(clusters.values())) == len({f"name:{f}" for f in firsts} | names) + len(unnamed)
    atlas = {n.cue_free[0].type for n in cue_free if clusters[n.id] == "name:atlas"}
    assert atlas == {"service", "team", "datastore"}
    # Clustered by name, the cue-free F1's interval is wider than by note.
    pooled = _pooled(cue_free_wrong=10)
    by_note = lre.decide(pooled, resamples=500)["a"]["cue_free_f1"]
    by_name = lre.decide(pooled, 500, {f"n{i}": str(i // 10) for i in range(40)})["a"]
    assert by_name["cue_free_f1"]["clusters"] == 4
    assert by_name["cue_free_f1"]["lb"] < by_note["lb"]


class _TypedLoom:
    """A Loom server behind an arm's `_post`. Each write states one memory whose entities
    are the note's labelled spans, its distractor last; a typed namespace types the first
    of them a service. `degraded` maps an op to the notes its next answers carry, and
    `refuse` an op to the calls it fails with a 503 first; `attempts` records each op's
    request budget; `tune` is the answer to `namespace.tune`."""

    def __init__(self, notes: list[lre.Note], typed: bool = True) -> None:
        self.sent: list[tuple[str, dict[str, object]]] = []
        self.tune: dict[str, object] = {}
        self.attempts: dict[str, set[int]] = {}
        self.degraded: dict[str, list[str]] = {}
        self.refuse: dict[str, int] = {}
        # namespace -> memory key -> its entities
        self.memories: dict[str, dict[str, list[str]]] = {}
        self._notes, self._typed, self._last = {n.text: n for n in notes}, typed, ""

    def __call__(self, op: str, body: dict[str, object], attempts: int = 1) -> dict[str, object]:
        self.sent.append((op, body))
        self.attempts.setdefault(op, set()).add(attempts)
        if self.refuse.get(op):
            self.refuse[op] -= 1
            request = httpx.Request("POST", f"http://loom.test/v1/{op}")
            raise httpx.HTTPStatusError("503", request=request, response=httpx.Response(503))
        canon = lre._graph_quality().canonical_entity_text
        held = self.memories.setdefault(str(body.get("namespace")), {})
        degraded = self.degraded.get(op, [])
        if op == "memory.set_from_messages":
            note = self._notes[body["messages"][0]["content"]]  # type: ignore[index]
            self._last = f"k{sum(map(len, self.memories.values())) + 1}"
            spans = (*note.entities, *note.untyped)
            held[self._last] = [canon(note.text[e.start : e.end]) for e in spans]
            return {
                "llm_provider": "p",
                "llm_model": "m",
                "written": [{"memory_key": self._last, "version": 1}],
                "tokens_in": 1200 if self._typed else 900,
                "tokens_out": 40,
                "segments": 1,
                "degraded": degraded,
            }
        if op == "memory.list":
            entries = [{"memory_key": k, "entities": v} for k, v in held.items()]
            return {"entries": entries, "truncated": False}
        if op == "facts.related":
            first = {v[0] for v in held.values() if v}
            typed = self._typed and body["entity"] in first
            return {"entity_type": "service" if typed else "", "degraded": degraded}
        if op == "facts.list":
            row = _fact(held[self._last][0], "depend_on", "x")
            return {"rows": [{**row, "source_keys": [self._last]}]}
        if op == "namespace.tune":
            return self.tune
        return {}


def test_the_typed_arm_registers_its_ontology_before_each_namespace_s_first_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lre._bench_namespaces(), "_MINTED", [])
    server = _TypedLoom([GOLD])
    arm = lre.LoomTypedArm([GOLD], "http://loom.test", "run")
    arm._post = server  # type: ignore[method-assign]
    arm.extract(GOLD.text)
    assert [op for op, _ in server.sent] == [
        "namespace.register",
        *["namespace.register_ontology"] * 6,
        "memory.set_from_messages",
        "facts.list",
        "memory.list",
        "facts.related",
        "facts.related",
    ]
    registered = [body for op, body in server.sent if op == "namespace.register_ontology"]
    assert {b["namespace"] for b in registered} == {"run-loom-typed-n"}
    assert [(b["kind"], b["name"], b["status"]) for b in registered] == [
        (e["args"]["kind"], e["args"]["name"], "accepted") for e in lre.ONTOLOGY
    ]
    # Every call but the write sends a 5xx again: a read lost after the write loses the note.
    for op in ("namespace.register_ontology", "facts.list", "memory.list", "facts.related"):
        assert server.attempts[op] == {lre.RETRY_ATTEMPTS}, op
    assert server.attempts["memory.set_from_messages"] == {1}
    assert arm.extra["loom_entities"] == {"n": {"checkout-api": "service", "ledger-db": ""}}
    assert arm.extra["loom_calls"]["n"] == {
        "tokens_in": 1200,
        "tokens_out": 40,
        "segments": 1,
        "written": 1,
        "types_degraded": [],
    }


def test_a_refused_ontology_registration_is_retried_then_skips_its_note_not_the_run(
    loom: _FakeLoom,
) -> None:
    loom.refuse["namespace.register_ontology"] = lre.RETRY_ATTEMPTS - 1
    result = lre.run_arm("loom-typed", [GOLD], _loom_args())
    assert result["coverage"] == 1.0 and result["skipped"] == []
    sent = [op for op, _ in loom.calls].count("namespace.register_ontology")
    assert sent == len(lre.ONTOLOGY) + lre.RETRY_ATTEMPTS - 1
    # Refused past its budget, the registration skips the note, and the arm goes on.
    loom.calls.clear()
    loom.refuse["namespace.register_ontology"] = lre.RETRY_ATTEMPTS
    second = lre.Note("m", "plain", OWNED.text, OWNED.entities, OWNED.relations)
    result = lre.run_arm("loom-typed", [GOLD, second], _loom_args(loom_run="again"))
    assert result["coverage"] == 0.5 and [s.split(":")[0] for s in result["skipped"]] == ["n"]
    assert ("memory.set_from_messages", "again-loom-typed-m") in [
        (op, body.get("namespace")) for op, body in loom.calls
    ]


def test_one_namespace_registers_its_ontology_again_after_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lre._bench_namespaces(), "_MINTED", [])
    notes = lre.load_notes(lre.TYPED_FIXTURE)[:2]
    server = _TypedLoom(notes)
    server.refuse["namespace.register_ontology"] = 1
    arm = lre.LoomTypedArm(notes, "http://loom.test", "run", shared=True)
    arm._post = server  # type: ignore[method-assign]
    with pytest.raises(lre.NoteSkipped):
        arm.extract(notes[0].text)
    arm.extract(notes[1].text)
    ops = [op for op, _ in server.sent]
    assert ops.count("namespace.register") == 1
    assert ops.count("namespace.register_ontology") == 1 + len(lre.ONTOLOGY)
    assert ops.index("memory.set_from_messages") > ops.index("namespace.register_ontology")


def test_one_namespace_is_registered_once_and_read_after_the_last_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lre._bench_namespaces(), "_MINTED", [])
    notes = lre.load_notes(lre.TYPED_FIXTURE)[:3]
    server = _TypedLoom(notes)
    arm = lre.LoomTypedArm(notes, "http://loom.test", "run", shared=True)
    arm._post = server  # type: ignore[method-assign]
    for note in notes:
        arm.extract(note.text)
    ops = [op for op, _ in server.sent]
    assert ops.count("namespace.register") == 1 and ops.count("namespace.register_ontology") == 6
    assert "memory.list" not in ops, "a shared namespace is read once, after the last note"
    server.degraded["facts.related"] = ["facts.related: entity_types_unread (TimeoutError)"]
    server.attempts.clear()
    arm.finish()
    assert server.attempts == dict.fromkeys(
        ("memory.list", "facts.list", "facts.related"), {lre.RETRY_ATTEMPTS}
    )
    assert list(server.memories) == ["run-loom-typed"]
    held = server.memories["run-loom-typed"]
    names = sorted({e for v in held.values() for e in v})
    assert sorted(arm.extra["loom_namespace"]["entities"]) == names
    assert len(arm.extra["loom_namespace"]["types_degraded"]) == len(names)
    # Each note keeps the triples its own memories state.
    triples = [arm.extra["loom_triples"][n.id][0][0] for n in notes]
    assert triples == [held[f"k{i}"][0] for i in (1, 2, 3)]


def test_a_shared_namespace_keeps_a_note_s_triple_its_full_source_keys_left_out() -> None:
    text = "Checkout-api depends on ledger-db."
    others = [f"o{i}" for i in range(lre.SOURCE_KEYS_SHOWN)]
    rows = [
        {**_fact("checkout-api", "depend_on", "ledger-db"), "source_keys": others},
        {**_fact("cart-service", "depend_on", "ledger-db"), "source_keys": others},
        {**_fact("checkout_api", "call", "ledger-db"), "source_keys": ["mine"]},
        {**_fact("checkout-api", "use", "ledger-db"), "source_keys": others[:3]},
    ]
    kept = lre.own_rows(text, {"mine"}, rows)
    # The first lists 10 other keys and joins two names the note holds; the second names a
    # service it does not; the fourth lists all its few keys, none the note's.
    assert [r["relation"] for r in kept] == ["depend_on", "call"]


PLAN = {"arms": ["loom-extract", "loom-typed"], "repeats": 1}


def test_the_typed_summary_reports_baselines_treatment_and_a_void_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results, notes = _typed_runs(monkeypatch)
    summary = lre.typed_summary(notes, results, 50, PLAN)
    assert summary is not None
    assert list(summary["arms"]) == [
        "loom-extract",
        "shape",
        "loom-typed",
        "always-service",
        "suffix",
        "suffix-canonical",
    ]
    arms = summary["arms"]
    assert arms["loom-extract"]["all_f1"] == 0.0
    assert arms["loom-typed"]["prompt_tokens_per_memory"] == 1200.0
    assert arms["suffix"]["span_recall"] == arms["loom-typed"]["span_recall"] == 1.0
    (proof,) = summary["treatment"]
    assert proof["typed_entities"] == len(notes) and not summary["void"]
    assert proof["prompt_gain_median"] == 300.0
    assert [h["skipped"] + h["types_degraded"] for h in summary["health"]] == [0, 0]
    assert summary["excluded"] == {"notes": 0, "of": 6, "cue_free": 0, "cue_free_of": 4}
    decision = summary["decision"]
    assert decision["withheld"] == [] and decision["d"]["pass"] is None, "no A/A pair"
    # The typed arm types no cue-free entity. The bound rests on the 4 notes with a
    # cue-free label, not all 6.
    assert decision["a"]["cue_free_f1"]["clusters"] == 4
    assert (decision["a"]["pass"], decision["ship"]) == (False, False)
    rendered = lre.render_typed(summary)
    assert "  (a) FAIL: cue-free typed F1" in rendered and "above 0 (A/A band None)" in rendered
    assert "not below minus the margin, max(0.02, A/A band)" in rendered
    assert "left out of every arm: 0 of 6 notes, 0 of 4 cue-free" in rendered
    assert "Decision: do not ship" in rendered and "| loom-typed |" in rendered
    assert "median prompt gain 300.0 tokens\n" in rendered
    assert "loom-typed repeat 0: 0 of 6 notes skipped, 0 with entity types degraded" in rendered
    # A file that holds no run plan cannot show that every planned run is in it.
    unplanned = lre.typed_summary(notes, results, resamples=50)
    assert unplanned is not None
    assert unplanned["decision"] == {"ship": None, "withheld": ["the file holds no run plan"]}
    assert "arms" not in unplanned, "a withheld summary holds no score"
    # A typed run that read no type back proves nothing ran: the result is void.
    stored = results[1]["loom_entities"]
    results[1]["loom_entities"] = {k: dict.fromkeys(v, "") for k, v in stored.items()}
    void = lre.typed_summary(notes, results, 50, PLAN)
    assert void is not None and void["void"] and void["decision"]["ship"] is None
    assert "a" not in void["decision"], "a void result reads no bound"
    rendered = lre.render_typed(void)
    assert "Decision: void" in rendered and "(a)" not in rendered and "Run health" in rendered
    assert "| arm |" not in rendered and "Treatment proof:" in rendered
    # A rescore recomputes the summary from the entities and the plan the file stores.
    rescored, copied = lre.rescore({"plan": PLAN, "arms": results}, notes)
    assert copied == [] and rescored["typed"] == void


def _typed_runs(
    monkeypatch: pytest.MonkeyPatch,
    degraded: dict[str, list[str]] | None = None,
    ids: list[str] | None = None,
    aa: bool = False,
) -> tuple[list[dict[str, object]], list[lre.Note]]:
    """loom-extract, loom-typed and, with `aa`, loom-typed-aa over 6 typed notes (or the
    notes `ids` names), each as a run stores it."""
    monkeypatch.setattr(lre._bench_namespaces(), "_MINTED", [])
    corpus = lre.load_notes(lre.TYPED_FIXTURE)
    notes = [n for n in corpus if n.id in ids] if ids else corpus[238:244]
    arms = [("loom-extract", lre.LoomExtractArm), ("loom-typed", lre.LoomTypedArm)]
    results = []
    for name, cls in arms + ([("loom-typed-aa", lre.LoomTypedArm)] if aa else []):
        arm = cls(notes, "http://loom.test", "run")
        server = _TypedLoom(notes, cls.typed)
        arm._post = server  # type: ignore[method-assign]
        for note in notes:
            server.degraded = (degraded or {}).get(note.id, {}) if cls.typed else {}
            arm.extract(note.text)
        stored = {"arm": name, "available": True, "notes": len(notes), "skipped": []}
        results.append(stored | arm.extra)
    return results, notes


def _set_prompt_tokens(results: list[dict[str, object]], tokens: list[tuple[int, int]]) -> None:
    """Each note's untyped and typed `tokens_in`, in note order."""
    untyped, typed = (r["loom_calls"].values() for r in results[:2])  # type: ignore[attr-defined]
    for (u, t), u_call, t_call in zip(tokens, untyped, typed, strict=True):
        u_call["tokens_in"], t_call["tokens_in"] = u, t


def _prompt_tokens(run: dict[str, object], tokens: int) -> None:
    for call in run["loom_calls"].values():  # type: ignore[attr-defined]
        call["tokens_in"] = tokens


def test_the_types_block_is_read_on_the_median_prompt_gain_not_each_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results, notes = _typed_runs(monkeypatch)
    # Every typed write carries the 151-token block. Two untyped writes make one extra
    # relation backfill call the typed verbs spare (-295), and one typed write makes an
    # extra call of its own (+603): a note's tokens total all of its model calls.
    tokens = [(13013, 13164), (13459, 13164), (13030, 13181), (13456, 13161)]
    tokens += [(13037, 13640), (13018, 13169)]
    _set_prompt_tokens(results, tokens)
    gains = [t - u for u, t in tokens]
    assert sum(g > 0 for g in gains) / len(gains) < 0.9, "a share of longer prompts voids it"
    summary = lre.typed_summary(notes, results, 50, PLAN)
    assert summary is not None and summary["treatment"][0]["prompt_gain_median"] == 151.0
    assert not summary["void"]
    assert "median prompt gain 151.0 tokens\n" in lre.render_typed(summary)
    # A typed prompt no longer than the untyped one on most notes: the block did not reach it.
    _set_prompt_tokens(results, [(13013, 13013)] * 3 + [(13013, 13164)] * 2 + [(13459, 13164)])
    summary = lre.typed_summary(notes, results, 50, PLAN)
    assert summary is not None and summary["treatment"][0]["prompt_gain_median"] == 0.0
    assert summary["void"] and summary["decision"] == {"ship": None, "withheld": []}
    assert "median prompt gain 0.0 tokens  VOID" in lre.render_typed(summary)


def test_every_typed_run_shows_the_types_block_against_its_own_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, notes = _typed_runs(monkeypatch, aa=True)
    second, _ = _typed_runs(monkeypatch, aa=True)
    for k, results in enumerate((first, second)):
        for r in results:
            r["repeat"] = k
    plan = {"arms": ["loom-extract", "loom-typed", "loom-typed-aa"], "repeats": 2}

    def summary() -> dict[str, object]:
        out = lre.typed_summary(notes, [*first, *second], 50, plan)
        assert out is not None
        return out

    proofs = summary()["treatment"]
    assert [(t["arm"], t["repeat"], t["prompt_gain_median"]) for t in proofs] == [
        ("loom-typed", 0, 300.0),
        ("loom-typed-aa", 0, 300.0),
        ("loom-typed", 1, 300.0),
        ("loom-typed-aa", 1, 300.0),
    ]
    assert not summary()["void"] and summary()["decision"]["withheld"] == []
    # The second typed repeat lacks the block. Pooled with the first by note, it would
    # still read 150 tokens longer than the untyped arm.
    _prompt_tokens(second[1], 900)
    assert summary()["void"] and summary()["treatment"][2]["prompt_gain_median"] == 0.0
    _prompt_tokens(second[1], 1200)
    # The A/A run, which sets the noise band, lacks the block.
    _prompt_tokens(first[2], 900)
    assert summary()["void"]
    _prompt_tokens(first[2], 1200)
    # One typed run in two typed nothing: the result is void though the other did.
    entities = first[2]["loom_entities"]
    first[2]["loom_entities"] = {k: dict.fromkeys(v, "") for k, v in entities.items()}
    assert summary()["void"] and "  VOID" in lre.render_typed(summary())
    first[2]["loom_entities"] = entities
    # A run whose provider reports no tokens cannot show the block: the decision waits.
    _prompt_tokens(second[2], 0)
    assert not summary()["void"]
    assert summary()["decision"] == {
        "ship": None,
        "withheld": ["loom-typed-aa repeat 1 has no prompt tokens beside loom-extract's"],
    }


def test_a_note_any_run_skipped_is_left_out_of_every_arm_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = lre.load_notes(lre.TYPED_FIXTURE)
    ids = [n.id for n in (*corpus[:30], *corpus[240:261])]
    results, notes = _typed_runs(monkeypatch, ids=ids)
    cue_free = next(n.id for n in notes if n.category == lre.CUE_FREE)

    def skip(run: dict[str, object], note: str) -> None:
        del run["loom_entities"][note], run["loom_triples"][note]  # type: ignore[attr-defined]
        run["skipped"] = [f"{note}: HTTPStatusError: 503"]

    # loom-typed failed on a cue-free note after its write; loom-extract read one more name
    # there.
    skip(results[1], cue_free)
    results[0]["loom_entities"][cue_free]["invoice"] = ""  # type: ignore[index]
    summary = lre.typed_summary(notes, results, 50, PLAN)
    assert summary is not None
    assert summary["excluded"] == {"notes": 1, "of": 51, "cue_free": 1, "cue_free_of": 21}
    assert summary["decision"]["withheld"] == [], "1 note in 51 is within 2%"
    assert summary["arms"]["loom-typed"]["span_recall"] == 1.0, "a failed request is no miss"
    assert summary["arms"]["loom-extract"]["span_precision"] == 1.0, "and leaves both arms"
    assert "left out of every arm: 1 of 51 notes, 1 of 21 cue-free" in lre.render_typed(summary)
    # The other arm skips another note: each run is within 2%, the 2 notes they leave out
    # together are not.
    skip(results[0], notes[0].id)
    summary = lre.typed_summary(notes, results, 50, PLAN)
    assert summary is not None
    assert summary["decision"]["withheld"] == ["2 of 51 notes are left out, skipped in some run"]


def test_the_decision_resamples_the_notes_of_a_name_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = [f"cue_free-datastore-{i:03d}" for i in range(5, 11)]
    results, notes = _typed_runs(monkeypatch, ids=ids)
    assert {lre.note_clusters(notes)[n.id] for n in notes} == {"name:granary", "name:vault"}
    summary = lre.typed_summary(notes, results, 50, PLAN)
    assert summary is not None and summary["decision"]["withheld"] == []
    assert summary["decision"]["b"]["all_f1"]["clusters"] == 2


def test_null_precision_resamples_the_notes_of_a_distractor_value_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = lre.load_notes(lre.TYPED_FIXTURE)
    by_value: dict[str, list[str]] = {}
    for n in corpus:
        if n.untyped:
            by_value.setdefault(n.text[n.untyped[0].start : n.untyped[0].end], []).append(n.id)
    assert len(by_value) == 12
    null = lre.null_clusters(corpus)
    assert len({null[n.id] for n in corpus if n.untyped}) == 12
    ids = [i for value in sorted(by_value)[:2] for i in by_value[value][:3]]
    results, notes = _typed_runs(monkeypatch, ids=ids)
    assert len({lre.note_clusters(notes)[i] for i in ids}) > 2, "the names would split them"
    summary = lre.typed_summary(notes, results, 50, PLAN)
    assert summary is not None and summary["decision"]["withheld"] == []
    assert summary["decision"]["c"]["null_precision"]["clusters"] == 2


def test_a_typed_run_file_of_the_decision_run_is_rescored(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A run file in the layout `--typed --arms loom-extract,loom-typed,loom-typed-aa
    # --repeats 2` writes, cut to the fields `--rescore` reads: three typed notes, every
    # server call answered by `_TypedLoom`.
    path = lre.TYPED_FIXTURE.with_name("service_notes_typed_run.json")
    stored = json.loads(path.read_text())
    out = tmp_path / "rescored.json"
    monkeypatch.setattr(sys, "argv", ["lre", "--rescore", str(path), "--out", str(out)])
    assert lre.main() == 0
    printed, written = capsys.readouterr().out, json.loads(out.read_text())
    assert "copied unchanged" not in printed
    raw = ("loom_calls", "loom_entities", "loom_triples", "skipped", "repeat")
    assert [{k: a[k] for k in raw} for a in written["arms"]] == [
        {k: a[k] for k in raw} for a in stored["arms"]
    ]
    typed = written["typed"]
    assert typed["excluded"] == {"notes": 0, "of": 3, "cue_free": 0, "cue_free_of": 1}
    assert [t["prompt_gain_median"] for t in typed["treatment"]] == [300] * 4
    assert typed["decision"]["withheld"] == [] and "d" in typed["decision"]
    assert "Decision: " in printed and "  (d) " in printed


def test_degraded_entity_types_or_skipped_notes_withhold_the_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unread = ["memory.set_from_messages: entity_types_unread (TimeoutError)"]
    dropped = ["memory.bulk_set: entity_types_dropped (OperationalError)"]
    first, second = (n.id for n in lre.load_notes(lre.TYPED_FIXTURE)[238:240])
    degraded = {
        first: {"memory.set_from_messages": unread},
        second: {"memory.set_from_messages": dropped, "facts.related": ["facts.related: x"]},
    }
    results, notes = _typed_runs(monkeypatch, degraded)
    assert results[1]["loom_calls"][first]["types_degraded"] == unread  # type: ignore[index]
    summary = lre.typed_summary(notes, results, 50, PLAN)
    assert summary is not None and not summary["void"]
    health = {h["arm"]: h for h in summary["health"]}
    assert (health["loom-typed"]["types_degraded"], health["loom-extract"]["types_degraded"]) == (
        2,
        0,
    )
    assert health["loom-typed"]["degradations"] == {
        "memory.set_from_messages: entity_types_unread": 1,
        "memory.bulk_set: entity_types_dropped": 1,
    }, "a read note that is not about entity types is not counted"
    assert summary["decision"]["withheld"] == [
        "loom-typed repeat 0 degraded entity types on 2 of 6 notes"
    ]
    assert summary["decision"]["ship"] is None
    rendered = lre.render_typed(summary)
    assert "Decision: unresolved: loom-typed repeat 0 degraded entity types on 2" in rendered
    # A note skipped in the untyped arm withholds it too.
    results, notes = _typed_runs(monkeypatch)
    calls, entities = results[0]["loom_calls"], results[0]["loom_entities"]
    del calls[first], entities[first]  # type: ignore[attr-defined]
    results[0]["skipped"] = [f"{first}: HTTPStatusError: 503"]
    summary = lre.typed_summary(notes, results, 50, PLAN)
    assert summary is not None
    assert summary["decision"]["withheld"] == [
        "loom-extract repeat 0 skipped 1 of 6 notes",
        "1 of 6 notes are left out, skipped in some run",
    ]
    assert summary["decision"] == {"ship": None, "withheld": summary["decision"]["withheld"]}
    assert "(a)" not in lre.render_typed(summary), "a withheld decision reads no bound"
    # A note that failed after its write keeps its call: it is counted once, as skipped.
    results, notes = _typed_runs(monkeypatch, {first: {"memory.set_from_messages": unread}})
    results[1]["skipped"] = [f"{first}: ReadTimeout"]
    summary = lre.typed_summary(notes, results, 50, PLAN)
    assert summary is not None
    typed = summary["health"][1]
    assert (typed["notes"], typed["skipped"], typed["types_degraded"]) == (6, 1, 0)


def test_a_missing_run_withholds_the_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    results, notes = _typed_runs(monkeypatch)
    for r in results:
        r["repeat"] = 0
    again, _ = _typed_runs(monkeypatch)
    for r in again:
        r["repeat"] = 1
    plan = {**PLAN, "repeats": 2}
    # The second typed repeat never reached its server.
    unavailable = {"arm": "loom-typed", "available": False, "reason": "connect refused"}
    runs = [*results, again[0], unavailable | {"repeat": 1, "coverage": 0.0}]
    summary = lre.typed_summary(notes, runs, 50, plan)
    assert summary is not None and not summary["void"]
    assert summary["decision"] == {
        "ship": None,
        "withheld": ["loom-typed repeat 1 did not run: connect refused"],
    }
    rendered = lre.render_typed(summary)
    assert "Decision: unresolved: loom-typed repeat 1 did not run" in rendered
    assert "(a)" not in rendered and "loom-extract repeat 1: 0 of 6 notes skipped" in rendered
    # A run cut before its last arm ended holds fewer runs than its plan.
    summary = lre.typed_summary(notes, [*results, again[0]], 50, plan)
    assert summary is not None
    assert summary["decision"]["withheld"] == ["loom-typed ran 1 of 2 planned runs"]
    # A run cut between repeats holds every arm's first repeat only.
    summary = lre.typed_summary(notes, results, 50, plan)
    assert summary is not None
    assert summary["decision"]["withheld"] == [
        "loom-extract ran 1 of 2 planned runs",
        "loom-typed ran 1 of 2 planned runs",
    ]
    # A run cut before loom-typed ran still prints the decision, withheld.
    summary = lre.typed_summary(notes, [results[0]], 50, PLAN)
    assert summary is not None
    assert summary["decision"] == {"ship": None, "withheld": ["loom-typed ran 0 of 1 planned runs"]}
    assert "Decision: unresolved: loom-typed ran 0 of 1 planned runs" in lre.render_typed(summary)
    # Every typed run missing: the decision is still withheld, not left out.
    summary = lre.typed_summary(notes, [results[0], unavailable], 50, PLAN)
    assert summary is not None and summary["decision"]["ship"] is None
    assert summary["decision"]["withheld"] == ["loom-typed repeat 0 did not run: connect refused"]


def _draft(name: str, kind: str, members: list[str]) -> dict[str, object]:
    """A tune draft as `namespace.tune` words it."""
    named = ", ".join(f"`{m}`" for m in members)
    rationale = (
        f"A model grouped {len(members)} of the namespace's 5 most connected untyped entities "
        f"as `{name}`: {named}. Extraction is offered the accepted types."
    )
    return {"proposed": name, "rationale": rationale, "apply": lre._accept(kind, name)}


DRAFTED = {
    "notes": ["t"],
    "untyped_written": ["t"],
    "typed_written": ["t"],
    "health": [],
    "untyped": {
        "entities": dict.fromkeys(
            ("checkout-api", "auth-gateway", "ledger", "vault", "payment"), ""
        )
    },
    "tunes": [
        {
            "latency_s": 1.0,
            "model_used": True,
            "skipped": [],
            "drafts": [
                _draft("microservice", "entity_type", ["checkout-api", "auth-gateway", "ledger"]),
                _draft("store", "entity_type", ["ledger", "vault", "payment"]),
                _draft("org_unit", "entity_type", ["payment", "checkout-api", "vault"]),
                _draft("own_by", "relation_verb", []),
                _draft("call", "relation_verb", []),
                _draft("notes.md", "relation_verb", []),
            ],
        },
        {"latency_s": 3.0, "model_used": True, "skipped": ["x"], "drafts": []},
    ],
    "typed": {
        "entities": {
            "checkout-api": "microservice",
            "ledger": "store",
            "payment": "org_unit",
            "invoice": "org_unit",
            "session": "",
        },
        "triples": [],
    },
}


def _labelled_names(names: dict[str, str]) -> list[lre.Note]:
    """One note naming each of `names` with its label."""
    text = " ".join(names)
    starts = [text.index(n) for n in names]
    entities = tuple(E(s, s + len(n), k) for s, (n, k) in zip(starts, names.items(), strict=True))
    return [lre.Note("t", lre.CUE_FREE, text, entities, ())]


def test_a_drafted_type_recovers_a_label_most_of_its_members_carry_and_covers() -> None:
    names = {"checkout-api": "service", "auth-gateway": "service", "ledger": "datastore"}
    names |= {"vault": "datastore", "payment": "team"}
    notes = _labelled_names(names)
    scores = lre.score_drafts(notes, DRAFTED)
    first, second = scores["calls"]
    # `microservice`: 2 of 3 members services, and both of the namespace's services. `store`:
    # 2 of 3 datastores. `org_unit` holds the one team, but a third of its members only.
    assert first["recovered"] == {"microservice": "service", "store": "datastore"}
    assert first["types_recovered"] == 2 and second["types_recovered"] == 0
    assert (first["verbs"], first["verbs_recovered"]) == (
        ["own_by", "call", "notes.md"],
        ["own_by"],
    )
    assert first["identifier_named"] == ["notes.md"]
    rationale = DRAFTED["tunes"][0]["drafts"][0]["rationale"]  # type: ignore[index]
    assert lre.draft_members(rationale) == ["checkout-api", "auth-gateway", "ledger"]
    # The second namespace reads each drafted type as the label it recovered. An entity of
    # a drafted type that recovered none is typed, not left untyped: `invoice` counts
    # against null precision and `session` for it.
    assert (scores["typed"]["all_precision"], scores["typed"]["all_recall"]) == (1.0, 0.4)
    assert scores["typed"]["null_precision"] == 0.5
    assert (scores["typed_entities"], scores["latency_p95_s"]) == (4, 3.0)
    # The first namespace, scored on the same layout: every labelled name, none typed.
    first_ns = scores["untyped"]
    assert (first_ns["span_precision"], first_ns["span_recall"], first_ns["all_recall"]) == (
        1.0,
        1.0,
        0.0,
    )
    assert lre.rescore(DRAFTED, notes)[0]["scores"] == scores
    shown = lre.render_drafts({**DRAFTED, "scores": scores})
    assert "types recovered 2/4" in shown and "| loom-extract |" in shown


def test_a_drafted_type_covers_a_label_held_by_more_names_than_a_draft_lists() -> None:
    services = [f"svc{i}-api" for i in range(30)]
    notes = _labelled_names(dict.fromkeys(services, "service"))
    full = _draft("component", "entity_type", services[: lre.TUNE_MAX_MEMBERS])
    half = _draft("unit", "entity_type", services[: lre.TUNE_MAX_MEMBERS // 2 - 1])
    report = {
        "notes": ["t"],
        "untyped_written": ["t"],
        "typed_written": ["t"],
        "untyped": {"entities": dict.fromkeys(services, "")},
        "tunes": [{"latency_s": 1.0, "model_used": True, "skipped": [], "drafts": [full, half]}],
        "typed": {"entities": {}, "triples": []},
    }
    # 12 members of the 30 services: half of the 12 a draft can list, not of the 30.
    (call,) = lre.score_drafts(notes, report)["calls"]
    assert call["recovered"] == {"component": "service"}


def test_the_draft_check_accepts_the_first_call_s_drafts_and_keeps_each_namespace_s_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lre._bench_namespaces(), "_MINTED", [])
    notes = lre.load_notes(lre.TYPED_FIXTURE)[238:242]
    server = _TypedLoom(notes)
    accept = {"op": "namespace.register_ontology", "args": {"kind": "entity_type"}}
    accept["args"] |= {"name": "microservice", "status": "accepted"}
    draft = {"proposed": "microservice", "rationale": "`microservice`: `a`", "apply": accept}
    guide = {"target": "memory.guide", "proposed": "g", "rationale": "", "apply": {}}
    server.tune = {"proposals": [{"target": "namespace.ontology", **draft}, guide]}
    server.tune |= {"model_used": True, "skipped": []}
    # The first namespace fails the second note's write; the second namespace writes it.
    refused = {notes[1].text}

    def post(arm: object, op: str, body: dict[str, object], attempts: int = 1) -> object:
        if op == "namespace.register_ontology":
            # The second namespace fails its first note's write and drops the others' types.
            refused.clear()
            refused.add(notes[0].text)
            server.degraded["memory.set_from_messages"] = ["memory.bulk_set: entity_types_dropped"]
        if op == "memory.set_from_messages" and body["messages"][0]["content"] in refused:  # type: ignore[index]
            server.refuse["memory.set_from_messages"] = 1
        return server(op, body, attempts)

    monkeypatch.setattr(lre.LoomExtractArm, "_post", post)
    monkeypatch.setattr(lre.LoomExtractArm, "load", lambda arm: arm.extra.update(instrument={}))
    args = argparse.Namespace(
        loom_url="http://loom.test", loom_run="run", loom_org="o", keep_namespaces=False, repeats=2
    )
    report = lre.check_drafts(notes, args)
    tuned = {str(b["namespace"]) for op, b in server.sent if op == "namespace.tune"}
    registered = [b for op, b in server.sent if op == "namespace.register_ontology"]
    assert len(tuned) == 1 and len(report["tunes"]) == 2
    assert [d["proposed"] for d in report["tunes"][0]["drafts"]] == ["microservice"]
    (body,) = registered
    assert body == {**accept["args"], "namespace": body["namespace"]}
    assert body["namespace"] not in tuned
    erased = [
        lre._bench_namespaces()._chunk_of(b)
        for op, b in server.sent
        if op.endswith("erasure.request")
    ]
    assert {ns for chunk in erased for ns in chunk} == {*tuned, body["namespace"]}
    health = [(h["notes"], h["skipped"], h["types_degraded"]) for h in report["health"]]
    assert health == [(4, 1, 0), (4, 1, 3)]
    # The second namespace is scored on the three notes it holds, the second note included.
    assert report["typed_written"] == sorted(n.id for n in notes if n is not notes[0])
    typed = report["scores"]["typed"]
    assert (report["scores"]["excluded"], typed["span_precision"], typed["span_recall"]) == (
        1,
        1,
        1,
    )
    shown = lre.render_drafts(report)
    assert "  second namespace (drafts accepted): 1 of 4 notes skipped, 3 with" in shown
    assert "Notes the second namespace holds no write of, left out: 1" in shown


def _one_namespace_runs(
    monkeypatch: pytest.MonkeyPatch, notes: list[lre.Note], refused: str
) -> list[dict[str, object]]:
    """loom-extract and loom-typed on one namespace each, loom-extract failing the write
    of the note whose text is `refused`."""
    monkeypatch.setattr(lre._bench_namespaces(), "_MINTED", [])
    runs = []
    for name, cls in (("loom-extract", lre.LoomExtractArm), ("loom-typed", lre.LoomTypedArm)):
        arm = cls(notes, "http://loom.test", "run", shared=True)
        server = _TypedLoom(notes, cls.typed)
        fails = refused if not cls.typed else ""

        def post(op: str, body: dict[str, object], attempts: int = 1, s=server, f=fails) -> object:
            if op == "memory.set_from_messages" and body["messages"][0]["content"] == f:  # type: ignore[index]
                s.refuse[op] = 1
            return s(op, body, attempts)

        arm._post = post  # type: ignore[method-assign]
        skipped = lre._ingest(arm, notes)
        runs.append({"arm": name, "available": True, "notes": len(notes), "skipped": skipped})
        runs[-1] |= arm.extra
    return runs


def test_one_namespace_scores_each_run_on_the_notes_its_namespace_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = lre.load_notes(lre.TYPED_FIXTURE)[200:260]
    plan = {"arms": ["loom-extract", "loom-typed"], "repeats": 1}
    whole = lre.typed_summary(notes, _one_namespace_runs(monkeypatch, notes, ""), 50, plan)
    # The first note names `growth-team` and `atlas-team`, which no other note names.
    runs = _one_namespace_runs(monkeypatch, notes, notes[0].text)
    cut = lre.typed_summary(notes, runs, 50, plan)
    assert whole is not None and cut is not None
    assert cut["excluded"]["notes"] == whole["excluded"]["notes"] + 1
    # loom-typed wrote the note loom-extract skipped: its names are its own spans, not misses.
    spans = ("span_precision", "span_recall", "all_f1")
    assert [cut["arms"]["loom-typed"][k] for k in spans] == [
        whole["arms"]["loom-typed"][k] for k in spans
    ]


def test_run_arms_names_each_repeat_s_run_and_writes_each_arm_as_it_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs: list[tuple[str, str]] = []

    def child(argv: list[str], check: bool) -> types.SimpleNamespace:
        arm, run = argv[argv.index("--arm") + 1], argv[argv.index("--loom-run") + 1]
        runs.append((arm, run))
        if len(runs) == 4:
            return types.SimpleNamespace(returncode=1)
        result = {"arm": arm, "available": True, "run": run}
        pathlib.Path(argv[argv.index("--result-json") + 1]).write_text(json.dumps(result))
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(lre, "subprocess", types.SimpleNamespace(run=child))
    out = tmp_path / "typed.json"
    argv = ["lre", "--typed", "--arms", "loom-extract,loom-typed", "--repeats", "2"]
    monkeypatch.setattr(sys, "argv", [*argv, "--loom-run", "dec", "--out", str(out)])
    with pytest.raises(SystemExit, match="arm 'loom-typed' failed"):
        lre.main()
    assert runs == [
        ("loom-extract", "dec-r0"),
        ("loom-typed", "dec-r0"),
        ("loom-extract", "dec-r1"),
        ("loom-typed", "dec-r1"),
    ]
    # The three arms that ended are written, each with its repeat.
    written = json.loads(out.read_text())
    assert written["dataset"] == "bench/fixtures/service_notes_typed.jsonl"
    assert [(a["arm"], a["run"], a["repeat"]) for a in written["arms"]] == [
        ("loom-extract", "dec-r0", 0),
        ("loom-typed", "dec-r0", 0),
        ("loom-extract", "dec-r1", 1),
    ]


def test_rescore_reads_the_dataset_its_file_names_and_refuses_another(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = lre.load_notes(lre.TYPED_FIXTURE)
    report = {
        "dataset": "bench/fixtures/service_notes_typed.jsonl",
        **{k: v for k, v in DRAFTED.items() if k != "notes"},
        "notes": [n.id for n in notes if n.category == lre.CUE_FREE][:3],
    }
    stored = tmp_path / "drafts.json"
    stored.write_text(json.dumps(report))

    def rescore(*extra: str) -> None:
        monkeypatch.setattr(sys, "argv", ["lre", "--rescore", str(stored), *extra])
        assert lre.main() == 0

    rescore()
    assert "types recovered" in capsys.readouterr().out
    rescore("--typed")
    with pytest.raises(SystemExit, match="scored against bench/fixtures/service_notes_typed"):
        rescore("--dataset", str(lre.FIXTURE))
    assert lre.rescore_dataset({}, None) == lre.FIXTURE, "a file that names none"
