"""No SDK sends its bound agent to the reads whose `agent` defaults to every agent's rows
(`OpFacts.every_agent`), unless the call names an agent: a client bound to one agent would
otherwise narrow the read to its own rows. The Java and .NET clients send `*` there from a
table this test holds to the registry. The Rust client's generated calls stamp no agent
there, and it sends `*` on `memory.search`."""

from __future__ import annotations

import re

import pytest

from scripts.codegen.common import every_agent_ops

JAVA = "sdk/java/src/main/java/com/clickhouse/loom/LoomClient.java"
DOTNET = "sdk/dotnet/src/ClickHouse.Loom/LoomClient.cs"

# Each file's table: the text between its opening and the end of the list.
TABLES = {
    JAVA: r"EVERY_AGENT_OPS\s*=\s*Set\.of\((.*?)\);",
    DOTNET: r"EveryAgentOps\s*=\s*new\(StringComparer\.Ordinal\)\s*\{(.*?)\};",
}


@pytest.mark.parametrize("path", sorted(TABLES))
def test_the_sdk_table_names_every_read_of_every_agent(path: str) -> None:
    """Fails when an SDK's table of every-agent reads misses one the registry marks, or
    names one it does not."""
    from server.core.paths import REPO_ROOT

    found = re.search(TABLES[path], (REPO_ROOT / path).read_text(), flags=re.DOTALL)
    assert found, f"{path} holds no table of every-agent reads"
    assert set(re.findall(r'"([a-z_.]+)"', found.group(1))) == set(every_agent_ops())


def test_the_rust_client_stamps_no_agent_on_a_read_of_every_agent() -> None:
    """Fails when the Rust client's generated identity policy stamps or defaults `agent` on
    an every-agent read: the bound agent would narrow the read to its own rows."""
    from scripts.codegen.sdk_rust_gen import operation_identity_fields
    from server.operations.registry import ALL_OPERATIONS

    ops = {op.name: op for op in ALL_OPERATIONS}
    stamped = [
        name
        for name in every_agent_ops()
        if "agent" in set().union(*operation_identity_fields(ops[name]))
    ]
    assert stamped == []
