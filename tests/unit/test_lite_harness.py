"""The integration suite's Lite harness (`tests/integration/_lite_server.py`): its
ClickHouse HTTP shim answers clickhouse-connect's HTTP clients as a server does,
does no better than Lite's own transport (no session survives a request), takes only
its one login and listens on loopback alone. The markers that skip what Lite cannot
run apply only under the harness, the zero server UUID's only while the engine reports
one."""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest_plugins = ("pytester",)

ROOT = Path(__file__).resolve().parents[2]

needs_chdb = pytest.mark.skipif(
    importlib.util.find_spec("chdb") is None, reason="chdb-core is not installed"
)

# chDB opens one engine per process, so the shim runs in a child of its own.
_SHIM = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from tests.integration._lite_server import ChdbHttpShim
    shim = ChdbHttpShim(Path(sys.argv[1]), user="loom", password="pw").start()
    print(shim.port, flush=True)
    sys.stdin.read()
    shim.stop()
    """
)


@pytest.fixture(scope="module")
def shim_port(tmp_path_factory: pytest.TempPathFactory) -> Iterator[int]:
    data = tmp_path_factory.mktemp("shim")
    child = subprocess.Popen(
        [sys.executable, "-c", _SHIM, str(data)],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert child.stdout is not None and child.stdin is not None
    try:
        yield int(child.stdout.readline())
    finally:
        child.stdin.close()
        child.wait(timeout=60)


def _client(port: int, **kwargs: Any) -> Any:
    import clickhouse_connect

    args = {"host": "127.0.0.1", "port": port, "username": "loom", "password": "pw"}
    return clickhouse_connect.get_client(**{**args, **kwargs})


@needs_chdb
def test_statements_reach_the_engine_as_over_a_server(shim_port: int) -> None:
    from clickhouse_connect.driver.exceptions import DatabaseError
    from clickhouse_connect.driver.external import ExternalData

    client = _client(shim_port, settings={"async_insert": 0})
    client.command("CREATE DATABASE IF NOT EXISTS loom")
    client.command(
        "CREATE TABLE loom.t (k UInt64, s String, at DateTime64(3)) ENGINE = MergeTree ORDER BY k"
    )
    summary = client.insert("loom.t", [[1, "a\tb", 0], [2, "c", 1]], column_names=["k", "s", "at"])
    assert summary.written_rows == 2
    rows = client.query(
        "SELECT k, s FROM loom.t WHERE s IN {s:Array(String)} ORDER BY k",
        parameters={"s": ["a\tb", "c"]},
    ).result_rows
    assert rows == [(1, "a\tb"), (2, "c")]
    assert client.command("SELECT count() FROM loom.t WHERE k > %(k)s", parameters={"k": 0}) == 2
    assert client.query("SELECT timezone(), getSetting('mutations_sync')").result_rows == [
        ("UTC", 0)
    ]
    updates = ExternalData(
        file_name="updates", data=b"2\tz\n", fmt="TabSeparated", structure=["k UInt64", "s String"]
    )
    client.command("INSERT INTO loom.t (k, s) SELECT k + 10, s FROM updates", external_data=updates)
    assert client.query("SELECT s FROM loom.t WHERE k = 12").result_rows == [("z",)]
    # A guarded INSERT ... SELECT reading the body through input(), as Loom sends a
    # carried batch to a server.
    guarded = (
        "INSERT INTO loom.t (k, s) SELECT k, s FROM input('k UInt64, s String') "
        "WHERE throwIf(k = 0, 'refused') = 0 FORMAT TabSeparated"
    )
    client.command(guarded, data="20\tguarded\n")
    with pytest.raises(DatabaseError, match="refused"):
        client.command(guarded, data="0\tnever\n")
    assert client.query("SELECT s FROM loom.t WHERE k IN (0, 20)").result_rows == [("guarded",)]
    client.command("DELETE FROM loom.t WHERE k = 20", settings={"lightweight_deletes_sync": 2})
    client.command(
        "DELETE FROM loom.t WHERE k = {k:UInt64}",
        parameters={"k": 12},
        settings={"lightweight_deletes_sync": 2},
    )
    assert client.command("SELECT count() FROM loom.t") == 2
    client.close()


@needs_chdb
def test_a_compressed_async_insert_and_an_engine_error(shim_port: int) -> None:
    import clickhouse_connect
    from clickhouse_connect.driver.exceptions import DatabaseError

    async def round_trip() -> list[tuple[Any, ...]]:
        client = await clickhouse_connect.get_async_client(
            host="127.0.0.1", port=shim_port, username="loom", password="pw", compress=True
        )
        try:
            await client.command(
                "CREATE TABLE IF NOT EXISTS default.z (k UInt64) ENGINE = MergeTree ORDER BY k"
            )
            await client.insert("default.z", [[k] for k in range(100)], column_names=["k"])
            with pytest.raises(DatabaseError) as refused:
                await client.query("SELECT * FROM default.missing")
            assert refused.value.code == 60
            return list((await client.query("SELECT count() FROM default.z")).result_rows)
        finally:
            await client.close()

    assert asyncio.run(round_trip()) == [(100,)]


@needs_chdb
def test_only_the_statement_reaches_the_query_log(shim_port: int) -> None:
    # A server takes settings with the request; the shim's SETs are not logged.
    client = _client(shim_port)
    client.query("SELECT 1", settings={"log_comment": "it.shim-log", "max_execution_time": 30})
    client.command("SYSTEM FLUSH LOGS query_log")
    logged = client.query(
        "SELECT query FROM system.query_log "
        "WHERE type = 'QueryFinish' AND log_comment = 'it.shim-log'"
    ).result_rows
    assert logged == [("SELECT 1\n FORMAT Native",)]
    client.close()


@needs_chdb
def test_no_session_outlives_its_request(shim_port: int) -> None:
    from clickhouse_connect.driver.exceptions import DatabaseError

    # As Lite's chDB client drops session_id: a temporary table is gone by the next call.
    client = _client(shim_port, session_id="one-session")
    client.command("CREATE TEMPORARY TABLE scratch (k UInt8)")
    with pytest.raises(DatabaseError):
        client.query("SELECT * FROM scratch")
    # A per-request setting applies to that request alone.
    assert client.command("SELECT getSetting('max_threads')", settings={"max_threads": 3}) == 3
    assert client.command("SELECT getSetting('max_threads')") != 3
    client.close()


@needs_chdb
@pytest.mark.parametrize(
    "login",
    [
        {"password": "wrong"},
        {"username": "loom_reader"},
        {"username": "default", "password": ""},
        {"settings": {"role": "analyst"}},
    ],
)
def test_only_the_one_login_is_taken(shim_port: int, login: dict[str, Any]) -> None:
    from clickhouse_connect.driver.exceptions import DatabaseError

    with pytest.raises(DatabaseError) as refused:
        _client(shim_port, **login).query("SELECT 1")
    assert refused.value.code == 516


def test_the_shim_listens_on_loopback_alone(tmp_path: Path) -> None:
    pytest.importorskip("chdb")
    from tests.integration._lite_server import ChdbHttpShim

    shim = ChdbHttpShim(tmp_path, user="loom", password="pw")
    try:
        assert shim.server.server_address[0] == "127.0.0.1"
    finally:
        shim.server.server_close()


def test_lite_markers_skip_only_under_the_harness(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytester.makeconftest(
        "from tests.integration.conftest import pytest_collection_modifyitems, pytest_configure"
    )
    pytester.makepyfile(
        test_lite="""
        import pytest

        @pytest.mark.lite_differs("runs as a second ClickHouse user")
        def test_reader_user():
            pass

        @pytest.mark.lite_zero_server_uuid
        def test_second_process():
            pass

        def test_plain():
            pass
        """
    )
    pytester.syspathinsert(ROOT)
    monkeypatch.delenv("LOOM_IT_LITE", raising=False)
    monkeypatch.delenv("LOOM_IT_LITE_ZERO_SERVER_UUID", raising=False)
    pytester.runpytest("-p", "no:randomly", "--strict-markers").assert_outcomes(passed=3)
    # The engine's zero server UUID means nothing off the harness.
    monkeypatch.setenv("LOOM_IT_LITE_ZERO_SERVER_UUID", "1")
    pytester.runpytest("-p", "no:randomly").assert_outcomes(passed=3)
    # Under the harness, a second process runs while the engine reports a server UUID
    # and skips while it reports a zero one.
    monkeypatch.setenv("LOOM_IT_LITE", "1")
    monkeypatch.delenv("LOOM_IT_LITE_ZERO_SERVER_UUID")
    result = pytester.runpytest("-p", "no:randomly", "-rs")
    result.assert_outcomes(passed=2, skipped=1)
    result.stdout.fnmatch_lines(["*Loom Lite: runs as a second ClickHouse user*"])
    monkeypatch.setenv("LOOM_IT_LITE_ZERO_SERVER_UUID", "1")
    result = pytester.runpytest("-p", "no:randomly", "-rs")
    result.assert_outcomes(passed=1, skipped=2)
    result.stdout.fnmatch_lines(["*while chdb-core reports a zero serverUUID()*"])


def test_the_harness_gives_pytest_no_store_or_settings_source() -> None:
    # An exported DSN, dotenv or settings file would point a Lite run, which has no
    # Postgres, at the Postgres authority or at a database beside its chDB store.
    from tests.integration._lite_server import suite_base

    exported = {
        "PATH": "/usr/bin",
        "LOOM_STORAGE_AUTHORITY": "postgres",
        "LOOM_PG_DSN": "postgres://x/cell",
        "LOOM_ROUTER_PG_DSN": "postgres://x/router",
        "LOOM_CH_HOST": "ch.example",
        "LOOM_ENV_FILE": "/tmp/loom.env",
        "LOOM_SETTINGS_FILE": "/tmp/loom.yaml",
    }
    base = suite_base(exported)
    assert base["PATH"] == "/usr/bin"
    assert base["LOOM_ENV_FILE"] == base["LOOM_SETTINGS_FILE"] == ""
    assert "LOOM_STORAGE_AUTHORITY" not in base
    assert "LOOM_CH_HOST" not in base
    assert not [k for k in base if k.startswith(("LOOM_PG_", "LOOM_ROUTER_PG_"))]


def test_auth_sets_the_suites_auth_env_and_reaches_run(monkeypatch: pytest.MonkeyPatch) -> None:
    # The tenant-isolation job's chdb check runs the harness with --auth: every process the
    # run starts gets LOOM_AUTH_REQUIRED=true and the test end-user issuer's variables.
    from tests.integration import _lite_server

    exported = {"LOOM_JWT_END_USER_ISSUERS_JSON": "{}", "LOOM_TEST_END_USER_KEY": "/k.pem"}
    assert _lite_server.suite_base(exported)["LOOM_AUTH_REQUIRED"] == "false"
    base = _lite_server.suite_base(exported, auth=True)
    assert base["LOOM_AUTH_REQUIRED"] == "true"
    assert base["LOOM_JWT_END_USER_ISSUERS_JSON"] == "{}"
    assert base["LOOM_TEST_END_USER_KEY"] == "/k.pem"

    seen: dict[str, Any] = {}

    def run(pytest_args: list[str], **kwargs: Any) -> int:
        seen.update(args=pytest_args, **kwargs)
        return 0

    monkeypatch.setattr(_lite_server, "run", run)
    assert _lite_server.main(["--auth", "-q", "tests/integration/test_x.py"]) == 0
    assert seen == {"args": ["-q", "tests/integration/test_x.py"], "keep": False, "auth": True}
