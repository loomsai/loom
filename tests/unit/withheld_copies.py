"""A withheld copy for the unit tests of the readers of the document store.

`withhold` puts into the process's stamp cache what a read of the namespace's stamps
would keep for one assigned source verified two days ago, which is past the default
bound, and answers a copy address under it. No statement runs, so a test needs no
scripted stamp read. The `_no_assigned_sources` fixture of `conftest.py` empties the
cache after each test.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import utc_now
from server.knowledge.app import copy_freshness
from server.knowledge.domain.assigned_source import assigned_uri

SOURCE_ID = "5a7c1d9e-3b2f-4c6a-9e8d-0f1a2b3c4d5e"


def withhold(org: str, namespace: str, document: str = "doc-1") -> str:
    """The address of a copy of a source of `namespace` nobody verified for two days."""
    stamp = copy_freshness.SourceStamp(SOURCE_ID, utc_now() - timedelta(days=2))
    copy_freshness._cache.put((org, namespace), (stamp,))
    return assigned_uri(SOURCE_ID, document)


def refuse_reads(monkeypatch: pytest.MonkeyPatch, store: Any, *names: str) -> None:
    """Each named function of `store` fails the test when it is called: a reader that
    asks the store before the bound reads a withheld copy."""
    for name in names:

        async def asked(*_a: Any, _name: str = name, **_k: Any) -> Any:
            raise AssertionError(f"{_name} was asked for a withheld copy")

        monkeypatch.setattr(store, name, asked)
