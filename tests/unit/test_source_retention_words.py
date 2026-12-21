"""A source's retention and retirements as the dashboard words them: its copy of the
kinds that take retention, of the server's bound and of the server's product names and
`kind_not_ready` sentence equals the server's, its no-retention label says what the SDK's
`loom sources show` prints, and it words every retirement mechanism the server records. The
dashboard's literals are read from `frontend/src/lib/knowledgeSources.ts`."""

from __future__ import annotations

import re
from pathlib import Path

from loom import cli_sources

from server.knowledge.domain import removals, source_controls

TS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "knowledgeSources.ts"


def _ts_record(name: str) -> dict[str, str]:
    """A `const NAME: Record<string, string> = {...};` literal of the TS file, exported or
    not."""
    text = TS.read_text()
    body = re.search(rf"const {name}: Record<string, string> = \{{(.*?)\}};", text, re.S)
    assert body, name
    return dict(re.findall(r'^\s*(\w+): "([^"]*)",$', body.group(1), re.M))


def _ts_list(name: str) -> set[str]:
    text = TS.read_text()
    body = re.search(rf"export const {name}: readonly string\[\] = \[(.*?)\];", text, re.S)
    assert body, name
    return set(re.findall(r'"([^"]+)"', body.group(1)))


def test_the_dashboard_offers_retention_on_the_kinds_the_server_applies_it_to() -> None:
    """Fails when the dashboard lets a kind's switch on that the server refuses
    (`kind_not_ready`), or keeps one off that it applies."""
    assert _ts_list("RETENTION_KINDS") == set(source_controls.RETENTION_KINDS)


def test_the_dashboard_bounds_the_days_as_the_server_does() -> None:
    text = TS.read_text()
    bound = re.search(r"export const MAX_RETENTION_DAYS = (\d+);", text)
    assert bound and int(bound.group(1)) == source_controls.MAX_RETENTION_DAYS


def test_the_dashboard_and_the_sdk_say_what_keeps_a_source_with_no_retention() -> None:
    kept = _ts_record("KEPT_WHILE")
    assert kept == dict(cli_sources.KEPT_WHILE)
    # Every kind that takes retention has its words, and Slack's too.
    assert set(source_controls.RETENTION_KINDS) | {"slack"} <= set(kept)


def test_the_dashboard_names_each_kind_as_the_servers_refusal_does() -> None:
    """Fails when the disabled switch's reason names a product otherwise than the server's
    `kind_not_ready` refusal, which the dashboard shows before any request."""
    assert _ts_record("PRODUCT_NAMES") == source_controls.KIND_NAMES
    said = str(source_controls.kind_not_ready("slack")).replace(
        "Slack", "${PRODUCT_NAMES[kind] ?? kind}"
    )
    assert f"`{said}`" in TS.read_text()


def test_the_dashboard_words_every_retirement_mechanism_the_server_records() -> None:
    """Fails when a mechanism the server records has no words in the Retirements panel,
    which would show its raw value, or the panel words one the server never records."""
    text = TS.read_text()
    body = re.search(r"const MECHANISM_WORDS: Record<string, string> = \{(.*?)\};", text, re.S)
    assert body
    worded = re.findall(r'^\s*(\w+|""): "[^"]*",$', body.group(1), re.M)
    # '' is a record written before records named their mechanism.
    assert {key.strip('"') for key in worded} == set(removals.MECHANISMS) | {""}
