"""The write-parity rig's statistics and the statement-shape lines, on made-up rounds."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bench import write_parity
from bench import write_parity_store as store
from bench.write_parity import (
    compare,
    pair_ratios,
    round_order,
    shape_counts,
    shape_lines,
    verdict,
)
from server.core.ch_statement_text import statement_shape

SLOT = "memory.set/sequential"


def _round(p50: float, p95: float = 20.0, *, server: float | None = None) -> dict[str, Any]:
    """One round of one slot: its client-side figures and, unless given, the same
    figures from the server side."""
    return {
        SLOT: {
            "client": {"p50": p50, "p95": p95, "p99": p95, "n": 100},
            "server": {"p50": p50 if server is None else server, "p95": p95},
            "ms": [p50] * 100,
        }
    }


class _Rounds:
    """A stand-in for the rig: each build's rounds in the order they are asked for."""

    def __init__(self, a: list[dict[str, Any]], b: list[dict[str, Any]]) -> None:
        self.left = {"A": list(a), "B": list(b)}
        self.asked: list[str] = []

    def __call__(self, build: str, schema: str) -> dict[str, Any]:
        self.asked.append(build)
        return self.left[build].pop(0)


def test_pairs_are_interleaved_a_b_b_a() -> None:
    # Fails when the round order is not A B B A A B B A A B B A.
    assert round_order(6) == "ABBAABBAABBA"
    rounds = _Rounds([_round(10.0)] * 12, [_round(10.0)] * 6)
    compare(rounds)
    assert "".join(rounds.asked) == "AAAAAA" + "ABBAABBAABBA"


def test_bar_uses_median_of_pair_ratios() -> None:
    # Fails when the verdict is computed from pooled calls or from one pair. Four pairs
    # are 4% slower and two much faster: the pooled p50 favours B, the median pair
    # ratio is 1.04.
    a = [10.0, 10.0, 10.0, 30.0, 25.0, 25.0]
    b = [10.4, 10.4, 10.4, 31.2, 10.0, 10.0]
    pairs = [(_round(x), _round(y)) for x, y in zip(a, b, strict=True)]
    pooled = [
        np.percentile([ms for r in side for ms in r[SLOT]["ms"]], 50)
        for side in zip(*pairs, strict=True)
    ]
    assert pooled[1] / pooled[0] <= 1.03, "the pooled p50 passes"
    client = pair_ratios(pairs, SLOT, "client")
    over = verdict("memory.set", client, pair_ratios(pairs, SLOT, "server"))
    assert over["verdict"] == "fail" and over["p50"] == "over"
    assert over["bar"] == "hot path" and round(over["median"]["p50"], 2) == 1.04

    # One outlier pair among six does not fail a run.
    pairs = [(_round(10.0), _round(10.0))] * 5 + [(_round(10.0), _round(25.0))]
    inside = verdict(
        "memory.set", pair_ratios(pairs, SLOT, "client"), pair_ratios(pairs, SLOT, "server")
    )
    assert (inside["verdict"], inside["p50"], inside["p95"]) == ("pass", "inside", "inside")


def test_an_administrative_act_is_held_to_its_own_bar() -> None:
    # Fails when promote and demote are held to the hot-path bar, or a hot path to theirs.
    pairs = [(_round(10.0), _round(12.0))] * 6
    client, server = pair_ratios(pairs, SLOT, "client"), pair_ratios(pairs, SLOT, "server")
    assert verdict("memory.promote", client, server)["verdict"] == "pass"
    assert verdict("memory.promote", client, server)["bar"] == "administrative act"
    assert verdict("memory.update", client, server)["verdict"] == "fail"
    assert verdict("knowledge.restore", client, server)["bar"] == "administrative act"


def test_the_plan_restores_each_document_it_added_and_deleted() -> None:
    # Fails when a restore is planned on a document that is live, when the deletes that
    # prepare it are measured, or when a restore's body carries the document's text.
    steps = {slot: calls for slot, _concurrency, calls in write_parity.plan(5000, 100)}
    added = [call["source_uri"] for call in steps["knowledge.add/sequential"]]
    slots = list(steps)
    first = slots.index("knowledge.add/sequential")
    assert slots[first : first + 3] == [
        "knowledge.add/sequential",
        "knowledge.delete",
        "knowledge.restore/sequential",
    ]
    assert "knowledge.delete" in write_parity.UNMEASURED
    for slot, op in (
        ("knowledge.delete", "knowledge.delete"),
        ("knowledge.restore/sequential", "knowledge.restore"),
    ):
        assert [(call["op"], call["source_uri"]) for call in steps[slot]] == [
            (op, uri) for uri in added
        ]
        body = write_parity.request_body(steps[slot][0], {})
        assert set(body) == {"org", "namespace", "source_uri"}


def test_rig_invalid_when_noise_over_limit() -> None:
    # Fails when a rig whose spread between rounds of one build exceeds 5% (p50) or 10%
    # (p95) reports a pass or measures a branch.
    for noisy in (_round(10.6), _round(10.0, p95=22.1)):
        rounds = _Rounds([_round(10.0)] * 5 + [noisy], [_round(10.0)] * 6)
        report = compare(rounds)
        assert report["exit_code"] != 0 and report["noise"]["valid"] is False
        assert "B" not in rounds.asked and "comparison" not in report
    quiet = _Rounds([_round(10.0)] * 5 + [_round(10.4, p95=21.9)] + [_round(10.0)] * 6, [])
    quiet.left["B"] = [_round(10.0)] * 6
    report = compare(quiet)
    assert report["noise"]["valid"] is True and report["exit_code"] == 0
    assert report["comparison"]["verdicts"][SLOT]["verdict"] == "pass"


def test_query_log_cross_check() -> None:
    # Fails when the client-side and server-side median ratios differ by more than 0.02
    # and the run still passes: the client sees no change, the statements took 3% longer.
    rounds = _Rounds([_round(10.0)] * 12, [_round(10.0, server=10.3)] * 6)
    report = compare(rounds)
    assert report["comparison"]["verdicts"][SLOT]["verdict"] == "inconclusive"
    assert report["exit_code"] != 0
    agreeing = _Rounds([_round(10.0)] * 12, [_round(10.1, server=10.2)] * 6)
    assert compare(agreeing)["comparison"]["verdicts"][SLOT]["verdict"] == "pass"


def test_an_op_the_base_does_not_serve_takes_no_bar() -> None:
    # Fails when a slot only build B answered is compared, fails the run, or is left
    # out of the report: its figures are B's, however slow, and no verdict.
    new = "memory.amend/sequential"
    with_new = {**_round(10.0), new: _round(500.0, p95=900.0)[SLOT]}
    rounds = _Rounds([_round(10.0)] * 12, [with_new] * 6)
    report = compare(rounds)
    part = report["comparison"]
    assert report["exit_code"] == 0 and list(part["verdicts"]) == [SLOT]
    assert part["unbarred"] == {new: {"p50": 500.0, "p95": 900.0}}
    assert new not in part["ratios"] and new not in report["noise"]["spread"]
    lines = write_parity.verdict_lines(report, "clickhouse")
    assert any(
        line.startswith(f"comparison {new} clickhouse: no bar") and "p50 500.000 ms" in line
        for line in lines
    )
    # Once the base serves the op it is held to the hot-path bar like any other.
    both = _Rounds([with_new] * 12, [with_new] * 6)
    report = compare(both)
    assert report["comparison"]["unbarred"] == {}
    assert report["comparison"]["verdicts"][new]["bar"] == "hot path"


def test_the_plan_sends_the_new_op_last_on_keys_of_its_own() -> None:
    # Fails when adding memory.amend changes a call of the slots before it, or an amend
    # names a key another call deleted or revised. Only the redactions follow it.
    steps = write_parity.plan(5000, 10)
    slots = [slot for slot, _c, _calls in steps]
    assert slots[-5:-3] == ["memory.amend/sequential", "memory.amend/concurrent"]
    assert slots[-6] == "knowledge.restore/sequential"
    amended = [c["n"] for _s, _c, calls in steps[-5:-3] for c in calls]
    earlier = {c["n"] for _s, _c, calls in steps[:-5] for c in calls if "n" in c}
    assert len(amended) == len(set(amended)) == 200 and not earlier & set(amended)
    body = write_parity.request_body(steps[-4][2][0], {})
    assert body["memory_key"] == f"k/{amended[100]}" and body["valid_from"] < body["valid_to"]
    assert steps == write_parity.plan(5000, 10), "the plan is not the same in every round"


def test_the_plan_ends_with_the_redactions() -> None:
    # Fails when a redaction names a key another call wrote, when a promoted version is
    # redacted while it is still its key's head, or when the redactions change a call
    # before them.
    steps = write_parity.plan(5000, 10)
    by_slot = {slot: calls for slot, _c, calls in steps}
    assert [slot for slot, _c, _calls in steps[-3:]] == [
        "memory.redact/sequential",
        write_parity.REWRITE,
        "memory.redact/promoted",
    ]
    assert [c for _s, c, _calls in steps[-3:]] == [1, 1, 1]
    stored = [c["n"] for c in by_slot["memory.redact/sequential"]]
    earlier = {c["n"] for _s, _c, calls in steps[:-3] for c in calls if "n" in c}
    assert len(stored) == len(set(stored)) == 20 and not earlier & set(stored)
    promoted = [c["n"] for c in by_slot["memory.promote/sequential"]]
    rewritten = by_slot[write_parity.REWRITE]
    assert [c["n"] for c in rewritten] == promoted[:10]
    assert {c["op"] for c in rewritten} == {"memory.update"}
    assert [c["n"] for c in by_slot["memory.redact/promoted"]] == promoted[:10]
    # The whole plan sends the brief's counts.
    whole = {slot: len(calls) for slot, _c, calls in write_parity.plan(250_000, 1)}
    assert (whole["memory.redact/sequential"], whole["memory.redact/promoted"]) == (200, 100)
    # A redaction names the memory and the version, the version as a string.
    key = f"k/{stored[0]}"
    body = write_parity.request_body(
        by_slot["memory.redact/sequential"][0], {key: "id-1"}, {key: 1_796_819_007_320_121_708}
    )
    assert body == {
        "org": write_parity.scale_load.SINGLE_ORG,
        "memory_id": "id-1",
        "version": "1796819007320121708",
    }


def _both(
    redact: tuple[float, float], promoted: tuple[float, float], p99: float | None = None
) -> dict[str, Any]:
    """A round of the two redaction slots, each with its p50 and p95. The promoted
    slot's 100 calls have that p50 and p95 and, when given, that p99."""
    p50, p95 = promoted
    slow = [p95] * 6 if p99 is None else [p95] * 4 + [p99] * 2
    return {
        "memory.redact/sequential": _round(*redact)[SLOT],
        "memory.redact/promoted": {**_round(p50, p95)[SLOT], "ms": [p50] * 94 + slow},
    }


def test_a_redaction_of_a_promoted_version_is_held_to_the_budget() -> None:
    # Fails when the promoted slot is held to a ratio bar or a noise limit, when a
    # build B whose p99 is over the op's budget passes on a p50 and a p95 inside it, or
    # when memory.redact of a version never promoted is held to the hot-path bar.
    budget = float(write_parity.OP_BUDGETS_P99_MS["memory.redact"])
    slot = "memory.redact/promoted"
    quiet = _both((100.0, 120.0), (100.0, 120.0))
    # The promoted slot is three times slower on B and noisy on A: neither fails it.
    a = [quiet] * 11 + [_both((100.0, 120.0), (160.0, 200.0))]
    b = [_both((120.0, 140.0), (300.0, 360.0), budget - 50)] * 6
    report = compare(_Rounds(a, b))
    part = report["comparison"]
    assert report["noise"]["valid"] is True and report["exit_code"] == 0
    assert list(part["verdicts"]) == ["memory.redact/sequential"] and slot not in part["ratios"]
    assert part["verdicts"]["memory.redact/sequential"]["bar"] == "administrative act"
    assert part["budgeted"][slot] == {
        "budget_ms": budget,
        "builds": {"A": {"p50": 100.0, "p95": 120.0}, "B": {"p50": 300.0, "p95": 360.0}},
        "p99_ms": budget - 50,
        "verdict": "pass",
    }
    lines = write_parity.verdict_lines(report, "clickhouse")
    assert any(
        line.startswith(f"comparison {slot} clickhouse: budget {budget:.0f} ms")
        and f"build B p50 300.000 ms, p95 360.000 ms; build B p99 {budget - 50:.3f} ms: pass"
        in line
        for line in lines
    )
    # The budget is a p99: a p95 under it does not pass calls whose p99 is over it.
    over = [_both((120.0, 140.0), (300.0, budget - 20), budget + 200)] * 6
    report = compare(_Rounds([quiet] * 12, over))
    assert report["comparison"]["budgeted"][slot]["p99_ms"] == budget + 200
    assert report["comparison"]["budgeted"][slot]["verdict"] == "fail"
    assert report["exit_code"] == 1
    # The p99 is of build B's calls pooled over its rounds: one slow round in six is 2
    # calls in 600, under the 1% a p99 leaves out, and four slow rounds are over it.
    inside = _both((120.0, 140.0), (300.0, 360.0))
    slow = _both((120.0, 140.0), (300.0, 360.0), budget + 200)
    report = compare(_Rounds([quiet] * 12, [slow] + [inside] * 5))
    assert report["comparison"]["budgeted"][slot]["verdict"] == "pass"
    report = compare(_Rounds([quiet] * 12, [slow, slow, inside] * 2))
    assert report["comparison"]["budgeted"][slot]["verdict"] == "fail"


def _statement(shape: str, **settings: str) -> dict[str, Any]:
    return {
        "query_kind": "Insert",
        "tables": ["loom.memory_versions", "loom.memory"],
        "written_rows": 1,
        "views": ["loom.memory_versions_mv:1"],
        "settings": settings,
        "query": f"INSERT INTO loom.memory ({shape}) FORMAT Native",
    }


def test_shape_lines_are_sorted_and_masked() -> None:
    # Fails when a deduplication token or a request id reaches a snapshot line, or when
    # two orders of the same statements give two files.
    rows = [
        _statement("b", log_comment="memory.set req-1234", insert_deduplication_token="tok-1"),
        _statement("a", log_comment="memory.set req-1234", wait_for_async_insert="1"),
        _statement("b", log_comment="memory.set req-1234", insert_deduplication_token="tok-2"),
    ]
    lines = shape_lines(shape_counts(rows))
    assert lines == shape_lines(shape_counts(rows[::-1])) == sorted(lines) and len(lines) == 2
    text = "\n".join(lines)
    assert "req-1234" not in text and "tok-" not in text
    assert "settings=[insert_deduplication_token=*, log_comment=*]" in text
    assert "settings=[log_comment=*, wait_for_async_insert=1]" in text
    assert "tables=[loom.memory, loom.memory_versions]" in text
    assert "views=[loom.memory_versions_mv:1]" in text and "written_rows=1" in text
    assert [line.endswith(" x2") for line in lines].count(True) == 1


def test_a_setting_that_follows_the_clickhouse_release_has_no_line() -> None:
    # Fails when a snapshot line would change with the replicas' ClickHouse version.
    rows = [
        _statement(
            "a",
            use_query_condition_cache="0",
            http_wait_end_of_query="1",
            wait_for_async_insert="1",
        )
    ]
    assert "settings=[wait_for_async_insert=1]" in shape_lines(shape_counts(rows))[0]


def test_only_a_named_statement_is_left_out_of_the_lines() -> None:
    # Fails when a statement is left out by its table: a new read of a registry table
    # must show as a line beside the refresh read that is left out.
    refresh = "SELECT count() AS n, sum(version) AS s FROM loom.blacklist_version"
    added = "SELECT version FROM loom.blacklist_version WHERE singleton = 0"
    rows = [
        {**_statement("a"), "tables": ["loom.blacklist_version"], "query": query}
        for query in (refresh, added, refresh)
    ]
    lines = shape_lines(shape_counts(rows, frozenset({statement_shape(refresh)})))
    assert len(lines) == 1 and lines[0].endswith(f"shape={statement_shape(added)}")
    assert len(shape_lines(shape_counts(rows))) == 2


def test_a_clickhouse_that_never_answers_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the store builder leaves its container behind after a start that
    # ran `docker run` and then timed out.
    removed: list[str] = []

    class NeverUp(store.Clickhouse):
        def start(self) -> None:
            raise RuntimeError("ClickHouse did not start")

        def stop(self) -> None:
            removed.append(self.name)

    monkeypatch.setattr(store, "Clickhouse", NeverUp)
    with pytest.raises(RuntimeError, match="did not start"):
        store.build(tmp_path / "snapshot", name="wp-test", tree=tmp_path, logs=tmp_path)
    assert removed == ["wp-test"]


def test_a_container_the_run_did_not_make_is_never_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a `docker run` refused for a name another container holds is followed
    # by the removal of that container.
    ran: list[list[str]] = []

    def docker(cmd: list[str], **kw: Any) -> Any:
        ran.append(cmd[:2])
        if cmd[1] == "run":
            raise store.subprocess.CalledProcessError(125, cmd)
        return store.subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(store.subprocess, "run", docker)
    ch = store.Clickhouse("held-by-another-run", tmp_path)
    with pytest.raises(store.subprocess.CalledProcessError):
        ch.start()
    ch.stop()
    assert ran == [["docker", "run"]]


def test_a_container_docker_made_and_could_not_start_removes_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the container is started without `--rm`: a `docker run` that made the
    # container and could not start it (its port was taken) exits non-zero and would
    # leave the name held for the next round.
    ran: list[list[str]] = []

    def docker(cmd: list[str], **kw: Any) -> Any:
        ran.append(cmd)
        raise store.subprocess.CalledProcessError(125, cmd)

    monkeypatch.setattr(store.subprocess, "run", docker)
    with pytest.raises(store.subprocess.CalledProcessError):
        store.Clickhouse("wp-test", tmp_path).start()
    with pytest.raises(store.subprocess.CalledProcessError):
        store.Postgres("wp-pg-test").start()
    for cmd, image in zip(ran, (store.gate.CH_IMAGE, store.PG_IMAGE), strict=True):
        assert cmd[:2] == ["docker", "run"] and "--rm" in cmd[: cmd.index(image)]


def test_a_removed_container_takes_its_anonymous_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a container the run made is removed without `-v`: the Postgres image
    # declares its data directory as a volume, and `docker rm -f` alone leaves that
    # volume, with the loaded store, on the host.
    ran: list[list[str]] = []

    def docker(cmd: list[str], **kw: Any) -> Any:
        ran.append(cmd)
        return store.subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(store.subprocess, "run", docker)
    made: list[store.Clickhouse | store.Postgres] = [
        store.Clickhouse("wp-test", tmp_path),
        store.Postgres("wp-pg-test"),
    ]
    for container in made:
        container.created = True
        container.remove()
    assert ran == [
        ["docker", "rm", "-f", "-v", "wp-test"],
        ["docker", "rm", "-f", "-v", "wp-pg-test"],
    ]


def test_a_postgres_that_never_answers_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the run leaves its Postgres container behind after a start that ran
    # `docker run` and then timed out.
    removed: list[str] = []

    class NeverUp(store.Postgres):
        def start(self) -> None:
            raise RuntimeError("Postgres did not start")

        def remove(self) -> None:
            removed.append(self.name)

    monkeypatch.setattr(store, "Postgres", NeverUp)
    monkeypatch.setenv("LOOM_PG_CONTAINER", "wp-pg-test")
    args = argparse.Namespace(schema_pair=False)
    with pytest.raises(RuntimeError, match="did not start"):
        write_parity.measured("postgres", tmp_path, {"B": tmp_path}, args)
    assert removed == ["wp-pg-test"]


def test_the_plan_runs_under_each_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a run measures one storage authority only, when `--authority` does not
    # narrow it to the one named, when a failed authority leaves the exit code 0, or when
    # the report does not name the settings `--server-env` gave both builds.
    asked: list[str] = []

    def measured(authority: str, *a: Any) -> dict[str, Any]:
        asked.append(authority)
        return {"exit_code": int(authority == "postgres"), "noise": {"spread": {}, "valid": True}}

    monkeypatch.setattr(write_parity, "measured", measured)
    monkeypatch.setattr(store, "docker_reachable", lambda: True)
    monkeypatch.setattr(write_parity, "_git", lambda *a: "base")
    monkeypatch.setattr(write_parity.gate, "base_tree", lambda rev, into: into)
    monkeypatch.setattr(write_parity.gate, "worktree_copy", lambda into: into)
    out = tmp_path / "report.json"
    assert write_parity.main(["--out", str(out)]) == 1
    assert asked == ["clickhouse", "postgres"]
    report = json.loads(out.read_text())
    assert sorted(report["authorities"]) == ["clickhouse", "postgres"]
    # The report names the image of each store its figures were measured on.
    assert (report["image"], report["pg_image"]) == (store.gate.CH_IMAGE, store.PG_IMAGE)
    assert report["server_env"] == {}
    window = "--server-env=LOOM_RETENTION_MEMORY_DAYS=3650"
    assert write_parity.main(["--out", str(out), "--authority", "clickhouse", window]) == 0
    assert asked[2:] == ["clickhouse"]
    report = json.loads(out.read_text())
    assert list(report["authorities"]) == ["clickhouse"] and "pg_image" not in report
    assert report["server_env"] == {"LOOM_RETENTION_MEMORY_DAYS": "3650"}


def test_a_failed_round_keeps_the_report_of_the_authority_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Fails when a round that failed under the second authority discards the finished
    # report of the first, or leaves the exit code 0.
    def measured(authority: str, *a: Any) -> dict[str, Any]:
        if authority == "postgres":
            raise write_parity.RoundFailed("memory.set answered 503")
        return {"exit_code": 0, "noise": {"spread": {}, "valid": True}}

    monkeypatch.setattr(write_parity, "measured", measured)
    monkeypatch.setattr(store, "docker_reachable", lambda: True)
    monkeypatch.setattr(write_parity, "_git", lambda *a: "base")
    monkeypatch.setattr(write_parity.gate, "base_tree", lambda rev, into: into)
    monkeypatch.setattr(write_parity.gate, "worktree_copy", lambda into: into)
    out = tmp_path / "report.json"
    assert write_parity.main(["--out", str(out)]) == 1
    report = json.loads(out.read_text())
    assert list(report["authorities"]) == ["clickhouse"] and report["exit_code"] == 1
    assert report["failed"] == {"postgres": "memory.set answered 503"}
    printed = capsys.readouterr().out
    assert "memory.set answered 503" in printed and "rig valid" in printed
    # With no authority finished there is nothing to write.
    out.unlink()
    assert write_parity.main(["--out", str(out), "--authority", "postgres"]) == 1
    assert not out.exists()


def test_a_build_server_runs_the_postgres_authority_on_the_run_database(tmp_path: Path) -> None:
    # Fails when a round of the Postgres authority starts a server of the ClickHouse
    # authority, or a round of the ClickHouse authority is given a Postgres.
    server = store.BuildServer("a1", tmp_path, 8123, tmp_path)
    assert not {"LOOM_STORAGE_AUTHORITY", "LOOM_PG_DSN"} & set(server.env())
    server.pg_dsn = "postgres://loom:loomdev@127.0.0.1:5/loom"
    env = server.env()
    assert (env["LOOM_STORAGE_AUTHORITY"], env["LOOM_PG_DSN"]) == ("postgres", server.pg_dsn)


def test_server_env_reaches_every_round_of_both_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when `--server-env` reaches one build alone, is dropped after the first
    # round, or loses to a value the rig sets itself.
    started: list[tuple[str, dict[str, str]]] = []

    class Ch:
        port = 8123

        def __init__(self, *a: Any) -> None: ...
        def start(self) -> None: ...
        def remove(self) -> None: ...
        def client(self) -> None: ...

    class Server(store.BuildServer):
        url = "http://127.0.0.1:1"

        def start(self) -> None:
            started.append((self.name, self.env()))

        def stop(self) -> None: ...

    monkeypatch.setattr(store, "restore", lambda snapshot, data: None)
    monkeypatch.setattr(store, "Clickhouse", Ch)
    monkeypatch.setattr(store, "BuildServer", Server)
    monkeypatch.setattr(write_parity.Rig, "_measure", lambda self, ch, url: {})
    p = argparse.ArgumentParser()
    p.add_argument("--server-env", action="append", default=[], type=write_parity.server_setting)
    args = p.parse_args(
        [
            "--server-env=LOOM_RETENTION_MEMORY_DAYS=3650",
            "--server-env=LOOM_AUTH_REQUIRED=true",
        ]
    )
    args.keys, args.calls_divisor = store.KEYS, 100
    rig = write_parity.Rig(tmp_path, {"A": tmp_path, "B": tmp_path}, {"B": tmp_path}, args)
    for build in "ABBA":
        rig.run_round(build, "B")
    assert [name for name, _ in started] == ["a1", "b2", "b3", "a4"]
    for _, env in started:
        assert env["LOOM_RETENTION_MEMORY_DAYS"] == "3650"
        assert env["LOOM_AUTH_REQUIRED"] == "true"
    # Without the option a round's server carries no setting of the kind.
    args.server_env = []
    write_parity.Rig(tmp_path, {"A": tmp_path}, {"B": tmp_path}, args).run_round("A", "B")
    assert "LOOM_RETENTION_MEMORY_DAYS" not in started[-1][1]


@pytest.mark.parametrize("text", ["LOOM_X", "PATH=/tmp", "=1", "LOOM_=1"])
def test_server_env_takes_only_a_loom_setting(text: str) -> None:
    # Fails when the option changes a variable of the run's environment that is no
    # setting, or takes a name with no value.
    with pytest.raises(argparse.ArgumentTypeError):
        write_parity.server_setting(text)
    assert write_parity.server_setting("LOOM_A=b=c") == ("LOOM_A", "b=c")


def test_a_round_database_is_a_copy_of_the_template(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when a round of the Postgres authority keeps the rows of the round before
    # it, or when a Postgres container the run did not start is removed.
    ran: list[list[str]] = []

    def docker(cmd: list[str], **kw: Any) -> Any:
        ran.append(cmd)
        return store.subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(store.subprocess, "run", docker)
    postgres = store.Postgres("wp-pg-test")
    postgres.restore(write_parity.template("B"))
    assert [cmd[:3] for cmd in ran] == [["docker", "exec", "wp-pg-test"]] * 2
    assert ran[0][-1] == "DROP DATABASE IF EXISTS loom WITH (FORCE)"
    assert ran[1][-1] == 'CREATE DATABASE loom TEMPLATE "loom_store_b"'
    postgres.remove()
    assert len(ran) == 2
