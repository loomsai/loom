"""A tracker source's feed report: `loom tracker-feed sync` records how its run ended in
one `loom.code_index_state` row per source, and `tracker.source.list` answers it as
`feed`. The row holds a provider name, a time and a result code of a closed set, never
an exception's text."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.tracker.store.source.qa_intel as qi
from server.auth.context import current_auth_var
from server.cli import tracker_feed as cli
from server.clients import linear, linear_feed
from server.clients.github_feed import FeedProviderError, FeedTokenRefused
from server.core.github_values import FeedInputError
from server.core.lease_writes import FenceUnavailableError
from server.tracker.api.models import TrackerSourceListInput
from server.tracker.app import github_feed as feed
from server.tracker.app import sources
from server.tracker.domain.github_feed import FeedCapacityError
from tests.unit.markdown_links import anchors
from tests.unit.test_tracker_source_list import GRANTS, ORG, ROWS, _auth, _Ch, _upstream
from tests.unit.test_tracker_source_list import _cfg as _cfg
from tests.unit.tracked_files import ROOT

NOW = datetime(2026, 9, 16, 17, 27, 0, 654321, tzinfo=UTC)
WORDS = ROOT / "frontend" / "src" / "lib" / "trackerSources.ts"
PAGE = ROOT / "docs" / "features" / "tracker" / "overview.md"
REPORT = {
    "provider": "github",
    "last_run_at": "2026-09-16T17:27:00+00:00",
    "ok": True,
    "error": "",
}


class _Index:
    """The code index's state calls, recorded; a call named in `fail` raises."""

    def __init__(self, states: dict[tuple[str, str], Any] | None = None, fail: str = "") -> None:
        self.states, self.fail = states or {}, fail
        self.sets: list[tuple[Any, ...]] = []
        self.reads: list[list[tuple[str, str]]] = []

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        if self.fail == "set_state":
            raise RuntimeError("store down")
        self.sets.append((org, ns, key, value, detail))

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return {}

    async def all_state_many(self, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], Any]:
        if self.fail == "all_state_many":
            raise RuntimeError("store down")
        self.reads.append(list(pairs))
        return {pair: self.states.get(pair, {}) for pair in pairs}


@pytest.fixture
def index(monkeypatch: pytest.MonkeyPatch) -> _Index:
    out = _Index()
    monkeypatch.setattr("server.code.app.reads.code_index", lambda: out)
    return out


def _args(**over: Any) -> SimpleNamespace:
    return SimpleNamespace(**{"org": "o", "source": "qa", "repo": "acme/widgets", **over})


def _state(name: str, value: str) -> dict[str, Any]:
    """One stored `loom.code_index_state` row of a source, as the listing's read gets it."""
    return {
        "org": ORG,
        "namespace": f"tracker-source:{name}",
        "state_key": "feed",
        "state_value": value,
        "detail": "the last tracker feed run",
        "updated_at": NOW,
    }


async def _listed(monkeypatch: pytest.MonkeyPatch, ch: _Ch) -> dict[str, dict[str, Any]]:
    """`tracker.source.list` rows by source name, read over `ch` as a viewer of the org."""
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(qi, "query_rows", _upstream)
    token = current_auth_var.set(_auth())
    try:
        out = await sources.handle_tracker_source_list(TrackerSourceListInput(org=ORG))
    finally:
        current_auth_var.reset(token)
    return {s["name"]: s for s in out.sources}


# ---- the stored report -----------------------------------------------------------------


async def test_a_run_is_recorded_under_the_sources_state(
    index: _Index, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sources, "utc_now", lambda: NOW)
    await sources.record_feed_run("o", "qa", provider="github", ok=True)
    ((org, ns, key, value, detail),) = index.sets
    assert (org, ns, key) == ("o", "tracker-source:qa", "feed")
    assert key == sources.FEED_STATE_KEY and detail == "the last tracker feed run"
    # Exactly the four keys, the time in whole seconds with its offset.
    assert json.loads(value) == REPORT


@pytest.mark.parametrize(
    ("ok", "error"),
    [
        (False, "application key file is missing: /etc/keys/app.pem"),
        (True, "provider"),
        (False, ""),
    ],
    ids=["free-text", "a-code-on-success", "no-code-on-failure"],
)
async def test_only_a_known_code_is_stored(index: _Index, ok: bool, error: str) -> None:
    with pytest.raises(ValueError, match="unknown feed error code"):
        await sources.record_feed_run("o", "qa", provider="github", ok=ok, error=error)
    assert index.sets == []
    # The same call with a code of the set does write: the refusal is the code's alone.
    await sources.record_feed_run("o", "qa", provider="github", ok=False, error="provider")
    assert len(index.sets) == 1


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (FeedTokenRefused("http_401"), "credential"),
        (FeedProviderError("http_502"), "provider"),
        (FeedCapacityError("page limit"), "capacity"),
        (FeedInputError("record belongs to another deployment or schema"), "refused"),
        (TimeoutError(), "timeout"),
        (RuntimeError("anything else"), "internal"),
        (FenceUnavailableError("busy", kind="busy"), "internal"),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else v,
)
def test_each_failure_maps_to_its_code(failure: Exception, code: str) -> None:
    assert cli._error_code(failure) == code
    assert code in sources.FEED_ERROR_CODES


async def test_a_key_linear_refuses_reports_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    """The class decides the code: the Linear feed client raises the refused-credential
    class for a key the Linear client refuses, and the report takes no code from text."""

    async def refuse(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise linear.CredentialRefused("tracker feed", "credential_refused", status=401)

    monkeypatch.setattr(linear_feed.linear, "graphql_undrawn", refuse)
    with pytest.raises(FeedTokenRefused) as caught:
        await linear_feed._query("key", "query", {})

    assert cli._error_code(caught.value) == "credential"


@pytest.mark.parametrize(
    "failure",
    [
        linear.LinearError("tracker feed", "http_403", status=403),
        linear.RateLimited("tracker feed", "rate_limited", status=429, kind="ratelimited"),
        linear.NotFound("tracker feed", "not_found", status=200),
        linear.TooLarge("tracker feed", "too_large"),
        TimeoutError(),
    ],
    ids=lambda v: type(v).__name__,
)
async def test_another_linear_failure_reports_provider(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Only the refused key is `credential`: a 403, a rate limit, Linear's not-found
    error, an oversized answer and the request's time limit stay the provider failure."""

    async def fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise failure

    monkeypatch.setattr(linear_feed.linear, "graphql_undrawn", fail)
    with pytest.raises(FeedProviderError) as caught:
        await linear_feed._query("key", "query", {})

    assert not isinstance(caught.value, FeedTokenRefused)
    assert cli._error_code(caught.value) == "provider"


# ---- the command's report --------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (
            FeedInputError(
                "application key file is missing, unreadable or empty: /etc/keys/app.pem"
            ),
            "refused",
        ),
        (FeedProviderError("https://api.example/repos/acme/widgets http_502"), "provider"),
        (RuntimeError("ghp_x for acme/widgets at record.example"), "internal"),
    ],
    ids=["key-file", "provider-address", "token"],
)
async def test_the_report_holds_no_host_repository_or_token(
    index: _Index, monkeypatch: pytest.MonkeyPatch, failure: Exception, code: str
) -> None:
    async def provider(_record: Any, **_scope: Any) -> str:
        return "github"

    monkeypatch.setattr(feed, "feed_provider", provider)
    await cli._report(_args(), object(), "owner", failure)
    ((_org, ns, _key, value, detail),) = index.sets
    stored = ns + value + detail
    for text in (
        "/etc/keys/app.pem",
        "api.example",
        "acme/widgets",
        "http_502",
        "ghp_x",
        "record.example",
    ):
        assert text not in stored
    report = json.loads(value)
    assert (report["ok"], report["error"], report["provider"]) == (False, code, "github")


async def test_a_report_without_a_record_or_a_readable_provider_says_no_provider(
    index: _Index, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[Any] = []

    async def unreadable(record: Any, **_scope: Any) -> str:
        asked.append(record)
        raise FeedInputError("record belongs to another deployment or schema")

    monkeypatch.setattr(feed, "feed_provider", unreadable)
    # No record was opened: the provider is not asked for.
    await cli._report(_args(), None, "owner", FeedInputError("record database host refused"))
    assert asked == []
    record = object()
    await cli._report(_args(), record, "owner", None)
    assert asked == [record]
    first, second = (json.loads(call[3]) for call in index.sets)
    assert (first["provider"], first["ok"], first["error"]) == ("", False, "refused")
    assert (second["provider"], second["ok"], second["error"]) == ("", True, "")


async def test_a_report_that_cannot_be_written_is_one_stderr_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def down(*_a: Any, **_k: Any) -> None:
        raise OSError("secret text")

    monkeypatch.setattr(sources, "record_feed_run", down)
    await cli._report(_args(), None, "owner", None)
    printed = capsys.readouterr()
    assert printed.err == "tracker feed: run not reported: OSError\n"
    assert printed.out == "" and "secret text" not in printed.err


# ---- tracker.source.list ---------------------------------------------------------------


async def test_list_rows_carry_the_report(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = REPORT | {"provider": "linear", "ok": False, "error": "credential"}
    ch = _Ch(
        ROWS, GRANTS, [_state("qa", json.dumps(REPORT)), _state("clickstack", json.dumps(failed))]
    )
    by = await _listed(monkeypatch, ch)
    assert by["qa"]["feed"] == REPORT
    assert by["clickstack"]["feed"] == failed


@pytest.mark.parametrize("value", [None, "", "[]", "not json"])
async def test_a_source_with_no_report_answers_none(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    states = [] if value is None else [_state("qa", value)]
    by = await _listed(monkeypatch, _Ch(ROWS, GRANTS, states))
    assert "feed" in by["qa"] and by["qa"]["feed"] is None
    assert sources._feed_view(None if value is None else {"value": value}) is None


async def test_extra_stored_keys_are_not_served(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = REPORT | {"repository": "acme/widgets", "message": "http_502", "host": "h.example"}
    by = await _listed(monkeypatch, _Ch(ROWS, GRANTS, [_state("qa", json.dumps(stored))]))
    assert by["qa"]["feed"] == REPORT
    # A key the stored object lacks reads as unset, and a value of another type as text.
    assert sources._feed_view({"value": '{"provider": "github"}'}) == {
        "provider": "github",
        "last_run_at": "",
        "ok": False,
        "error": "",
    }
    assert sources._feed_view({"value": '{"ok": "yes", "error": 7}'}) == {
        "provider": "",
        "last_run_at": "",
        "ok": False,
        "error": "7",
    }


async def test_one_state_read_serves_every_source(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _Ch(ROWS, GRANTS)
    by = await _listed(monkeypatch, ch)
    assert set(by) == {"qa", "clickstack"}
    reads = [params for sql, params in ch.calls if "pairs" in params]
    assert [read["pairs"] for read in reads] == [
        [(ORG, "tracker-source:clickstack"), (ORG, "tracker-source:qa")]
    ]


async def test_an_unread_report_is_left_out_and_noted(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import degradations

    noted: list[str] = []
    monkeypatch.setattr(degradations, "partial", lambda _p, effect, _r="": noted.append(effect))
    monkeypatch.setattr("server.code.app.reads.code_index", lambda: _Index(fail="all_state_many"))
    by = await _listed(monkeypatch, _Ch(ROWS, GRANTS))
    assert set(by) == {"qa", "clickstack"}
    assert all("feed" not in row for row in by.values())
    assert "feed_unread" in noted


# ---- the dashboard's words -------------------------------------------------------------

_MAP = re.compile(r"export const FEED_ERROR_TEXT: Record<string, string> = \{(.*?)\n\};", re.DOTALL)
_CODE = re.compile(r"^\s*([a-z_]+):", re.MULTILINE)


def _constant(name: str) -> str:
    found = re.search(rf'^export const {name} = "([^"]+)";$', WORDS.read_text(), re.MULTILINE)
    assert found, f"{WORDS.name} no longer holds {name} as a plain string on one line"
    return found.group(1)


def test_the_dashboard_has_words_for_every_code() -> None:
    found = _MAP.search(WORDS.read_text(encoding="utf-8"))
    assert found, f"{WORDS.name} no longer holds FEED_ERROR_TEXT as a literal map"
    assert set(_CODE.findall(found.group(1))) == set(sources.FEED_ERROR_CODES)


def test_the_forms_link_names_a_heading_of_the_tracker_page() -> None:
    assert ROOT / "docs" / _constant("FILLS_DOCS_PAGE") == PAGE
    assert _constant("FILLS_DOCS_ANCHOR") in anchors(PAGE)
