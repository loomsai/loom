"""`loom.usage_meter` on a real ClickHouse (migration 172): a process's flush lands every
field, retried and late flushes never count twice, a restart's new process key adds to
the old one, and an expired month leaves by a whole-part drop.

Writers here follow the meter's protocol (a running total per key, one version per flush,
`async_insert`) on a sync client, so many can run at once; the meter's own flush is
checked on its own client."""

from __future__ import annotations

import asyncio
import random
import threading
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.core.ch import CHClient
from server.observability import usage_meter
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

_ASYNC = {"async_insert": 1, "wait_for_async_insert": 1}
_COLUMNS = ["org", "day", "meter", "process", "version", "value"]
_READ = """
SELECT org, meter, sum(v) AS value
FROM
(
    SELECT org, meter, argMax(value, version) AS v
    FROM loom.usage_meter
    WHERE org IN {orgs:Array(String)} AND day = {day:Date}
    GROUP BY org, day, meter, process
)
GROUP BY org, meter
"""


def _billed(client: Any, orgs: list[str], day: date) -> dict[tuple[str, str], int]:
    rows = client.query(_READ, parameters={"orgs": orgs, "day": day}).result_rows
    return {(org, meter): int(value) for org, meter, value in rows}


class _Writer:
    """One process: running totals, one version per flush, as usage_meter writes them."""

    def __init__(self, client: Any, day: date) -> None:
        self.client = client
        self.day = day
        self.process = str(uuid.uuid4())
        self.version = 0
        self.totals: dict[tuple[str, str], int] = {}
        self.changed: set[tuple[str, str]] = set()
        self.sent: list[list[list[Any]]] = []

    def add(self, org: str, meter: str, n: int) -> None:
        key = (org, meter)
        self.totals[key] = self.totals.get(key, 0) + n
        self.changed.add(key)

    def flush(self) -> None:
        if not self.changed:
            return
        self.version += 1
        rows = [
            [org, self.day, meter, self.process, self.version, self.totals[(org, meter)]]
            for org, meter in sorted(self.changed)
        ]
        self.client.insert("loom.usage_meter", rows, column_names=_COLUMNS, settings=_ASYNC)
        self.sent.append(rows)
        self.changed.clear()


def test_concurrent_writers_with_late_replays_count_each_increment_once() -> None:
    day = datetime.now(UTC).date()
    orgs = [unique_org("meter") for _ in range(4)]
    meters = list(usage_meter.METERS)
    stop = time.monotonic() + 60
    truth: dict[tuple[str, str], int] = {}
    lock = threading.Lock()
    errors: list[BaseException] = []
    replayer: list[_Writer] = []

    def run(replays: bool) -> None:
        client = ch_client_from_env()
        writer = _Writer(client, day)
        if replays:
            replayer.append(writer)
        rng = random.Random()
        try:
            while time.monotonic() < stop:
                for _ in range(rng.randint(1, 5)):
                    org, meter, n = rng.choice(orgs), rng.choice(meters), rng.randint(1, 9)
                    writer.add(org, meter, n)
                    with lock:
                        truth[(org, meter)] = truth.get((org, meter), 0) + n
                writer.flush()
                if replays and writer.sent and rng.random() < 0.3:
                    # An earlier flush retried late: a lower version, smaller totals.
                    old = rng.choice(writer.sent)
                    client.insert("loom.usage_meter", old, column_names=_COLUMNS, settings=_ASYNC)
                time.sleep(0.1)
        except BaseException as e:  # noqa: BLE001 — raised again in the test thread
            errors.append(e)
        finally:
            client.close()

    threads = [threading.Thread(target=run, args=(i == 0,)) for i in range(32)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert replayer and len(replayer[0].sent) > 10

    client = ch_client_from_env()
    try:
        assert _billed(client, orgs, day) == truth
        client.command("OPTIMIZE TABLE loom.usage_meter FINAL")
        assert _billed(client, orgs, day) == truth
        most = client.query(
            "SELECT max(c) FROM (SELECT count() AS c FROM loom.usage_meter "
            "WHERE org IN {orgs:Array(String)} GROUP BY org, day, meter, process)",
            parameters={"orgs": orgs},
        ).result_rows[0][0]
        assert most == 1
    finally:
        client.close()


def test_a_restarted_process_adds_to_the_day_it_already_counted() -> None:
    day = datetime.now(UTC).date()
    org = unique_org("meter-restart")
    client = ch_client_from_env()
    try:
        before = _Writer(client, day)
        for _ in range(3):
            before.add(org, "requests.read", 2)
            before.flush()
        after = _Writer(client, day)  # the same host after a restart: a new process key
        after.add(org, "requests.read", 1)
        after.flush()
        assert _billed(client, [org], day) == {(org, "requests.read"): 7}
    finally:
        client.close()


async def test_the_meters_flush_lands_every_field_under_its_tag() -> None:
    # A flush loop an earlier test left running on this loop would flush these totals
    # first and take their versions (`_no_usage_meter_loop` keeps one from starting).
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "usage-meter-flush"]
    org = unique_org("meter-flush")
    day = usage_meter._today()
    usage_meter.reset()
    usage_meter.add(org, "requests.write", 3)
    usage_meter.add(org, "provider.cost_nano_usd", 1_250)
    ch = CHClient()
    client = ch_client_from_env()

    def landed() -> list[tuple[Any, ...]]:
        rows = client.query(
            "SELECT org, day, meter, toString(process), version, value "
            "FROM loom.usage_meter FINAL WHERE org = {org:String} ORDER BY meter",
            parameters={"org": org},
        ).result_rows
        return [tuple(r) for r in rows]

    try:
        await ch.connect()
        try:
            # Each flush is read before the next one lands: the table is a
            # ReplacingMergeTree(version), and a background merge may fold a key's older
            # version away at any time.
            await usage_meter.drain(ch)
            first = landed()
            usage_meter.add(org, "requests.write", 1)
            await usage_meter.drain(ch)
            second = landed()
        finally:
            await ch.disconnect()
        process = usage_meter._process()
        assert first == [
            (org, day, "provider.cost_nano_usd", process, 1, 1_250),
            (org, day, "requests.write", process, 1, 3),
        ]
        # The second flush wrote the changed key alone, at the next version.
        assert second == [
            (org, day, "provider.cost_nano_usd", process, 1, 1_250),
            (org, day, "requests.write", process, 2, 4),
        ]
        client.command("SYSTEM FLUSH LOGS query_log")
        # The dev profile may already default async_insert, so query_log's Settings map need
        # not list it; the async queue's own flush row shows the insert took it.
        logged = client.query(
            "SELECT DISTINCT query_kind FROM system.query_log "
            "WHERE type = 'QueryFinish' AND has(tables, 'loom.usage_meter') "
            "AND event_time > now() - 600 AND log_comment = 'usage_meter.flush' "
            "ORDER BY query_kind"
        ).result_rows
        assert logged == [("AsyncInsertFlush",), ("Insert",)]
    finally:
        client.close()
        usage_meter.reset()


def test_an_expired_month_leaves_by_a_whole_part_drop() -> None:
    org = unique_org("meter-ttl")
    old = datetime.now(UTC).date() - timedelta(days=500)
    client = ch_client_from_env()
    try:
        create = client.query(
            "SELECT create_table_query FROM system.tables "
            "WHERE database = currentDatabase() AND name = 'usage_meter'"
        ).result_rows[0][0]
        assert "ttl_only_drop_parts = 1" in create
        client.insert(
            "loom.usage_meter",
            [[org, old, "requests.read", str(uuid.uuid4()), 1, 1]],
            column_names=_COLUMNS,
            settings={"async_insert": 0},
        )
        reasons: set[str] = set()
        for _ in range(60):
            client.command("SYSTEM FLUSH LOGS part_log")
            reasons = {
                r[0]
                for r in client.query(
                    "SELECT merge_reason FROM system.part_log WHERE table = 'usage_meter' "
                    "AND partition_id = {p:String} AND event_type = 'MergeParts'",
                    parameters={"p": old.strftime("%Y%m")},
                ).result_rows
            }
            if reasons:
                break
            time.sleep(1)
        assert reasons == {"TTLDropMerge"}
        left = client.query(
            "SELECT count() FROM loom.usage_meter WHERE org = {org:String}",
            parameters={"org": org},
        ).result_rows[0][0]
        assert left == 0
    finally:
        client.close()


# -- spend made outside a request, under the org of the rows it works on ----------

_PRICE_USD = 0.001  # one embed call, as a priced provider reports it


class _Charging:
    """The served embedder, charging `_PRICE_USD` per call through the cost accumulator
    as a provider's client reports its usage."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _charge(self) -> None:
        from server.observability import cost_accumulator

        self.calls += 1
        cost_accumulator.report_charge("text-embedding-3-small", _PRICE_USD)

    async def embed(self, text: str) -> list[float]:
        self._charge()
        return list(await self.inner.embed(text))

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self._charge()
        return list(await self.inner.embed_many(texts))


async def _spend_landed(ch: CHClient, org: str) -> int:
    """The spend this process metered for `org`, after one flush of its totals."""
    assert await usage_meter.flush(ch)
    client = ch_client_from_env()
    try:
        return _billed(client, [org], usage_meter._today()).get((org, usage_meter.COST), 0)
    finally:
        client.close()


@pytest.fixture
async def meter_ch() -> Any:
    """A connected shared client."""
    from server.core.ch import get_client
    from server.embedding import embedder

    embedder.reset()
    ch = get_client()
    await ch.connect()
    try:
        yield ch
    finally:
        embedder.reset()
        await ch.disconnect()


async def test_a_mirror_syncs_spend_is_metered_under_the_mirrors_org(meter_ch: Any) -> None:
    from server.core import request_work
    from server.core.naming import new_mirror_name
    from server.knowledge.app import private_sync
    from server.observability import cost_accumulator

    org, mirror = unique_org("meter-mirror"), new_mirror_name()
    with cost_accumulator.isolated_op():
        request_work.begin()
        with private_sync.scope():
            async with private_sync.mirror_costs(org, mirror, "knowledge_source_sync"):
                cost_accumulator.report_charge("fake-echo-1", 0.25)
    assert await _spend_landed(meter_ch, org) == 250_000_000


async def test_the_embedding_workers_spend_is_metered_under_the_rows_org(
    meter_ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from server.core.hashing import sha256_value
    from server.core.vectors.placeholders import placeholder
    from server.memory import store as M
    from server.memory.workers import embedding
    from server.settings import settings

    org, ns, text = unique_org("meter-embed"), "n", "clickhouse columnar speed"
    charging = _Charging(embedding.get_embedder())
    monkeypatch.setattr(embedding, "get_embedder", lambda: charging)
    row = M.build_first_version_row(
        {
            "org": org,
            "namespace": ns,
            "agent": "w",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "k",
            "memory_type": "semantic",
            "value": json.dumps(text),
            "value_json": "{}",
            "content_sha256": sha256_value(text),
            "confidence": 1.0,
            "actor": "process:itest",
            "source_class": "asserted",
            "version": M.next_version(),
        },
        now=datetime.now(UTC).replace(tzinfo=None),
    )
    await M.insert_memory_versions([row], ch=meter_ch)
    stub = placeholder(settings.embedding_dim)
    await meter_ch.execute(
        """
        INSERT INTO loom.memory_embeddings
          (org, namespace, agent, user_id, session_id, memory_key,
           memory_type, scope, content_excerpt, content_sha256, embedding_model,
           embedding_dim, embedding, memory_key_embedding, tombstoned_at, created_at)
        VALUES ({org:String}, {ns:String}, 'w', '-', '-', 'k',
                'semantic', 'private', {text:String}, {sha:FixedString(64)},
                'fake-ngram-1024', 0, {ph:Array(BFloat16)}, {ph:Array(BFloat16)}, NULL,
                now() - INTERVAL 1 MINUTE)
        """,
        {"org": org, "ns": ns, "text": text, "ph": stub, "sha": sha256_value(text)},
    )
    result = await embedding.run_pass(
        embedding.EmbeddingWorkerConfig(org_filter=org, namespace_filter=ns)
    )
    assert result.embedded_count == 1 and charging.calls >= 1, result
    assert await _spend_landed(meter_ch, org) == charging.calls * 1_000_000


def _code_entry(org: str, ns: str) -> Any:
    from server.code.domain.index import repos

    return repos.RepoConfig(
        org=org,
        namespace=ns,
        repo="example/meter",
        git_dir="",
        git_remote="",
        git_branch="main",
        path_prefixes=(),
        github_token="",
    )


async def test_code_embed_recoverys_spend_is_metered_under_the_rows_org(
    meter_ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.domain.index import repos
    from server.code.workers import embed_recovery
    from server.embedding import embedder

    org, ns = unique_org("meter-code"), "code"
    charging = _Charging(embedder.get_embedder())
    monkeypatch.setattr(embedder, "get_embedder", lambda: charging)
    monkeypatch.setattr(repos, "configured_repos", lambda: [_code_entry(org, ns)])
    # A stub as ingest leaves one when its embed failed: zeros at the column's width, dim 0.
    await meter_ch.execute(
        "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, "
        "content, embedding, embedding_dim) SETTINGS async_insert = 0 VALUES "
        "({org:String}, {ns:String}, {model:String}, 'src/a.py', generateUUIDv4(), "
        "'def fetch_rows(conn):\n    return conn.read()\n', "
        "arrayWithConstant(3072, toBFloat16(0)), 0)",
        {"org": org, "ns": ns, "model": charging.model_name},
    )
    result = await embed_recovery.run_pass()
    assert result.chunks_embedded == 1 and charging.calls >= 1, result
    assert await _spend_landed(meter_ch, org) == charging.calls * 1_000_000


async def test_a_waited_code_refresh_meters_its_passs_spend_once(
    meter_ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.code.app.index.ingest_pass as ingest_pass
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.api.models_ingest import CodeRefreshInput
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.app.ingest import handle_code_refresh
    from server.code.domain.index import repos
    from server.core import request_work
    from server.embedding import embedder
    from server.llm import customer
    from server.settings import settings

    org, ns = unique_org("meter-refresh"), "code"
    charging = _Charging(embedder.get_embedder())

    async def ingest(org: str = "", namespace: str = "") -> CodeIngestResult:
        # The pass embeds its chunks for the entry's org, as ingest_pass does.
        with customer.for_org(org, namespace=namespace):
            await charging.embed_many(["def fetch_rows(conn):\n    return conn.read()\n"])
        return CodeIngestResult(commits=1, head="c" * 40)

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(repos, "configured_repos", lambda: [_code_entry(org, ns)])
    monkeypatch.setattr(ingest_pass, "run_pass", ingest)
    bag = request_work.begin()
    bag.admitted = (org, ns)
    set_current_auth(
        AuthInfo(subject="sa:ci", org=org, namespaces=(ns,), roles=(), is_service_account=True)
    )
    try:
        out = await handle_code_refresh(CodeRefreshInput(org=org, namespace=ns, wait=True))
    finally:
        set_current_auth(None)
        request_work._current.set(None)
    assert out.triggered and charging.calls == 1
    assert await _spend_landed(meter_ch, org) == 1_000_000
