"""What the read-only cell checks share (`p1h_check`, `scan_slots_check`): the verdicts and
the exit code of each, a named check's printed lines, and the reads, each system table read
on every replica of the cell."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from server.core.ch_errors import error_code
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST

PASS = "PASS"
FAIL = "FAIL"
UNMEASURED = "NOT MEASURED"
RECORDED = "RECORDED"
EXIT = {PASS: 0, RECORDED: 0, FAIL: 1, UNMEASURED: 2}

_SYSTEM_TABLE = re.compile(r"\bsystem\.\w+")


def on_every_replica(sql: str, cluster: str) -> str:
    """`sql` with each system table read on every replica of `cluster`."""
    return _SYSTEM_TABLE.sub(lambda m: f"clusterAllReplicas('{cluster}', {m.group(0)})", sql)


def worst(verdicts: Collection[str]) -> str:
    """The run's verdict: a failed check, else one not measured, else a pass."""
    return FAIL if FAIL in verdicts else UNMEASURED if UNMEASURED in verdicts else PASS


@dataclass(frozen=True)
class Check:
    name: str
    verdict: str
    lines: list[str]

    def render(self) -> str:
        return "\n".join([f"{self.name}: {self.verdict}", *(f"  {line}" for line in self.lines)])


class ClusterReads:
    """Statements over a raw client, each sent with `log_comment` = `tag`."""

    def __init__(self, ch: Any, *, cluster: str, tag: str) -> None:
        self.ch, self.cluster, self.tag = ch, cluster, tag

    def rows(self, sql: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """The rows of one statement, each system table read on every replica."""
        if self.cluster and _SYSTEM_TABLE.search(sql):
            try:
                # every replica answers, or the read fails: a profile cannot skip one
                return self._select(
                    on_every_replica(sql, self.cluster), params, skip_unavailable_shards=0
                )
            except Exception as e:
                if error_code(e) != CLUSTER_DOESNT_EXIST:
                    raise
                print(
                    f"note: this server does not know cluster {self.cluster!r}; its own "
                    "system tables are read alone",
                    flush=True,
                )
                self.cluster = ""
        return self._select(sql, params)

    def _select(
        self, sql: str, params: Mapping[str, Any] | None, **settings_: Any
    ) -> list[dict[str, Any]]:
        result = self.ch.query(
            sql, parameters=dict(params or {}), settings={"log_comment": self.tag, **settings_}
        )
        return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]
