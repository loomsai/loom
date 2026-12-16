"""The integrity gauges must exist, read from the probe, and mean zero.

Silent integrity failures are the kind no level metric sees, for example:

  * memories stored and unsearchable while a backlog gauge that measures
    `embedding_dim = 0` reads 0, blind to a memory with no embedding row at all;
  * `memory.set` returning 200 before the row that makes a memory findable is
    durably visible;
  * caller-supplied `entities` written to `loom.memory_embeddings`, omitted from
    `loom.memory`, and then deleted by a worker that reads the omission as "not
    yet extracted".

These gauges assert a property that must hold for ALL rows, so they catch the
next instance of the class rather than one known bug.

The distinction matters for how they are read. A level gauge (`embed_pending`) is
expected to be non-zero and to drain. An invariant gauge is expected to be zero
forever, and a non-zero reading is a bug that has already happened, except the
ones ordinary data reads above zero (`ABOVE_ZERO_ON_ORDINARY_DATA`).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

METRICS = ROOT / "server" / "observability" / "metrics_gauges.py"
RULES = ROOT / "deploy" / "helm" / "loom" / "rules" / "workers.rules.yaml"

INVARIANT_GAUGES = {
    "loom.integrity.divergent_entities": "divergent_entities",
    "loom.integrity.orphan_vectors": "orphan_vectors",
    # Erasure residue outside the saga census.
    "loom.integrity.orphan_graph_namespaces": "orphan_graph_namespaces",
    # Live memory with no registry row (owner, kind, policy).
    "loom.integrity.live_ns_unregistered": "live_ns_unregistered",
    "loom.integrity.live_rows_unregistered": "live_rows_unregistered",
    # Row-level invariants search and the readers silently skip.
    "loom.integrity.dim0_with_vector": "dim0_with_vector",
    "loom.integrity.tombstone_status_drift": "tombstone_status_drift",
    "loom.integrity.active_past_valid_to": "active_past_valid_to",
    "loom.integrity.high_with_embedding": "high_with_embedding",
    # What the relink worker's last pass found unlinked.
    "loom.integrity.graph_facts_unlinked": "graph_facts_unlinked",
}


def test_probe_returns_every_invariant_key() -> None:
    """The census must return the keys the gauges read, or the gauges emit nothing at
    all — silently, because a missing key yields no Observation."""
    from server.observability import integrity_census, otel_probes

    columns = (*integrity_census.COUNTS, "mutations_pending", "graph_facts_unlinked")
    for key in INVARIANT_GAUGES.values():
        assert key in columns, (
            f"the census does not return {key!r}; the gauge reading it will "
            "emit no observations and the dashboard will look healthy"
        )
    # The readings are named by position: each statement computes them in this order.
    for names, sql in (
        ((*integrity_census.SLICE_COUNTS, "emptied", "open_live"), _census_sql()),
        (("mutations_pending", "graph_facts_unlinked"), otel_probes._LEVELS_SQL),
    ):
        at = [sql.index(f" AS {key}") for key in names]
        assert at == sorted(at)


def test_gauges_are_registered_against_those_keys() -> None:
    src = METRICS.read_text()
    for gauge, key in INVARIANT_GAUGES.items():
        assert f'name="{gauge}"' in src, f"{gauge} is not registered"
        assert f'_reading("{key}")' in src, f"{gauge} does not read {key!r} from the probe"


def _census_sql() -> str:
    from server.observability import integrity_census

    return integrity_census.slice_sql(
        " AND org = {slice_org:String}", bounded_below=False, bounded_above=False
    )


def test_invariant_queries_scope_to_live_rows() -> None:
    """A tombstoned memory legitimately has no vector, and a tombstoned vector
    legitimately has no memory. Counting those would make both gauges read
    non-zero permanently, and a gauge that is always red gets ignored."""
    sql = _census_sql()
    # The vector side reads live rows only; the memory side reads every FINAL row (the
    # drift count needs the tombstoned ones) and carries liveness as a flag every
    # join-shaped count is gated on.
    assert sql.count("WHERE tombstoned_at IS NULL AND org = {slice_org:String}") == 1
    assert "tombstoned_at IS NULL AS live" in sql
    assert "sum(is_m AND live) AS m_live" in sql
    assert "if(m_live = 0, e_vec, 0) AS orphan_vec" in sql


def test_embed_pending_counts_only_memories_that_get_a_vector() -> None:
    """Episodic, profile and `high` memories never get a vector, and the episodic
    ones grow with every session. Counting them would keep the backlog gauge
    rising on a healthy deployment, and a backlog alert on it would never clear."""
    from server.memory.domain.memory_types import NON_SEARCHABLE_TYPES
    from server.observability.state_inputs import state_inputs

    sql = _census_sql()
    assert "memory_type NOT IN {unembedded:Array(String)}" in sql
    assert "AND sensitivity != 'high' AS embeds" in sql
    assert "if(e_vec = 0, sum(is_m AND live AND embeds), 0) AS pending" in sql
    assert "sum(pending) AS n_pending" in sql and "sum(n_pending) AS embed_pending" in sql
    assert list(state_inputs().unembedded_memory_types) == sorted(NON_SEARCHABLE_TYPES)


def test_divergence_compares_sorted_arrays() -> None:
    """`entities` is an unordered set in practice. Comparing raw arrays would
    report divergence on ordering alone, which is noise, and noise is how a
    correctness signal gets muted."""
    assert _census_sql().count("arraySort(entities)") >= 2, (
        "both sides of the entities comparison must be arraySort()ed"
    )


def test_joins_use_the_full_tenancy_identity() -> None:
    """The same memory_key legitimately exists under different agents, users and
    sessions. Keying on (org, namespace, memory_key) alone produces a cross
    product that inflates the divergent count many times over.

    A correctness signal that exaggerates is worse than none: the first person to
    check one of its findings by hand stops trusting the rest."""
    sql = _census_sql()
    # memory <-> vector counts group on the full identity.
    assert "GROUP BY org, namespace, agent, user_id, session_id, memory_key" in sql


# The gauges ordinary data reads above 0: the alert rule leaves them out.
ABOVE_ZERO_ON_ORDINARY_DATA = {
    "loom.integrity.divergent_entities",
    "loom.integrity.orphan_graph_namespaces",
    "loom.integrity.tombstone_status_drift",
    "loom.integrity.active_past_valid_to",
}
# Left out too: the relink pass that counts these also links them, so the next pass reads 0.
FIXED_BY_THEIR_PASS = {"loom.integrity.graph_facts_unlinked"}


def test_descriptions_say_what_ordinary_data_reads() -> None:
    """These read differently from level gauges and the description is the only
    place a 3am reader learns that: either a non-zero value is a defect, or ordinary
    data reads above 0."""
    src = METRICS.read_text()
    for gauge in INVARIANT_GAUGES:
        idx = src.index(f'name="{gauge}"')
        # Up to the next gauge, whose description must not answer for this one.
        block = src[idx:].split("meter.create_observable_gauge", 1)[0]
        expected = (
            "Reads above 0 on ordinary data"
            if gauge in ABOVE_ZERO_ON_ORDINARY_DATA
            else "Should be 0"
        )
        assert expected in block, f"{gauge}'s description must say {expected!r}"


def test_the_alert_rule_reads_exactly_the_gauges_that_should_be_0() -> None:
    """A gauge that reads above 0 on ordinary data would keep the rule firing, and an
    invariant whose gauge it leaves out would break with no alert."""
    (group,) = yaml.safe_load(RULES.read_text(encoding="utf-8"))["groups"]
    (rule,) = [r for r in group["rules"] if r.get("alert") == "LoomIntegrityInvariantBroken"]
    read = set(re.findall(r"loom_integrity_(\w+)_ratio", rule["expr"]))
    should_be_0 = set(INVARIANT_GAUGES) - ABOVE_ZERO_ON_ORDINARY_DATA - FIXED_BY_THEIR_PASS
    assert read == {g.removeprefix("loom.integrity.") for g in should_be_0}
