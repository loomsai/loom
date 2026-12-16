"""The integration suite's removal of worker-marked source rows checks its own work."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._resources import remove_worker_sources, worker_history_orgs


class _Registry:
    """The sync ClickHouse client's two calls over raw rows counted by org; `deletes`
    says whether a DELETE removes anything."""

    def __init__(self, rows: dict[str, int], *, deletes: bool = True) -> None:
        self.rows, self.deletes = dict(rows), deletes
        self.commands: list[tuple[str, dict[str, Any]]] = []

    def command(self, sql: str, parameters: dict[str, Any], settings: dict[str, Any]) -> None:
        self.commands.append((sql, settings))
        if self.deletes:
            for org in parameters["orgs"]:
                self.rows.pop(org, None)

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> Any:
        named = (parameters or {}).get("orgs")
        held = sorted((o, n) for o, n in self.rows.items() if named is None or o in named)
        return SimpleNamespace(result_rows=held)


def test_a_removal_that_deletes_nothing_fails_and_names_the_org() -> None:
    """A delete that leaves the rows in place, as one with a wrong predicate would,
    fails the test that used it instead of passing with the rows still held."""
    client = _Registry({"it-held-00000000": 2, "it-other-00000000": 1}, deletes=False)
    with pytest.raises(AssertionError, match="it-held-00000000") as failure:
        remove_worker_sources(client, ["it-held-00000000"])
    # Another org's rows are not this cleanup's to report.
    assert "it-other-00000000" not in str(failure.value)


def test_a_removal_deletes_the_named_orgs_and_waits_for_the_delete() -> None:
    """Only the orgs a test named lose rows, each of them, and the delete is waited for:
    an unwaited one would leave the rows for the drill that runs next."""
    client = _Registry({"it-a-00000000": 1, "it-b-00000000": 3, "it-other-00000000": 1})
    remove_worker_sources(client, ["it-b-00000000", "it-a-00000000", "it-a-00000000"])
    assert worker_history_orgs(client) == {"it-other-00000000": 1}
    [(sql, settings)] = client.commands
    assert sql.startswith("DELETE FROM loom.knowledge_sources WHERE org IN ")
    assert settings == {"lightweight_deletes_sync": 2}


def test_a_test_that_named_no_org_issues_no_delete() -> None:
    client = _Registry({"it-other-00000000": 1})
    remove_worker_sources(client, [])
    assert client.commands == [] and client.rows == {"it-other-00000000": 1}
