"""memory.ask's tracker route over a fake tracker: the code namespace memory.ask reads, the
tracker bound to it, and the tracker's records of tests, releases and components."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

import server.tracker.app.binding as binding
from server.settings import settings
from server.tracker.domain.errors import TrackerUnavailable

ORG, CODE_NS, QA = "clickhouse", "code-clickhouse", "tracker-clickhouse"


class RouteSource:
    """A tracker's records of flaky tests, a release's items, components' risk and open
    issues; `down`: the flaky read raises."""

    def __init__(
        self,
        *,
        flaky: list[dict[str, Any]] | None = None,
        release: list[dict[str, Any]] | None = None,
        risk: dict[str, Any] | None = None,
        issues: list[dict[str, Any]] | None = None,
        down: bool = False,
    ) -> None:
        self.flaky, self.release, self.risk, self.issues, self.down = (
            flaky,
            release,
            risk,
            issues,
            down,
        )

    async def flaky_issues_matching(
        self, org: str, ns: str, name: str, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        if self.down:
            raise TrackerUnavailable("OPEN")
        return list(self.flaky or [])

    async def release_items(self, org: str, ns: str, version: str) -> list[dict[str, Any]]:
        return list(self.release or [])

    async def component_risk_latest(
        self, org: str, ns: str, comps: Any, *, unknown_lacks: bool = False
    ) -> dict[str, Any]:
        return dict(self.risk or {})

    async def open_issues_by_component(
        self, org: str, ns: str, component: str, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        return list(self.issues or [])


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> Callable[[RouteSource], RouteSource]:
    """memory.ask's code namespace `CODE_NS` in ORG, bound to the tracker QA; `wired(src)`
    makes `src` the tracker's reads."""
    monkeypatch.setattr(settings, "memory_ask_code_namespace", CODE_NS, raising=False)
    monkeypatch.setattr(settings, "memory_ask_code_org", ORG, raising=False)

    async def _authorized(org: str, code_ns: str, *, hides_answer: bool = True) -> str:
        return QA if code_ns == CODE_NS else ""

    monkeypatch.setattr(binding, "authorized_tracker_namespace", _authorized)
    holder: dict[str, Any] = {}
    import server.tracker.store.source as qs

    monkeypatch.setattr(qs, "TrackerSource", lambda org, ns: holder["src"])

    def _use(src: RouteSource) -> RouteSource:
        holder["src"] = src
        return src

    return _use


def ask_input(**kw: Any) -> Any:
    """A memory.ask input on `demo` naming no code namespace; `kw` overrides."""
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": "demo",
        "code_namespace": "",
        "code_org": "",
    }
    base.update(kw)
    return SimpleNamespace(**base)
