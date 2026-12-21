"""The reference rules Loom ships (server/knowledge/domain/reference_rules_defaults.json)
load, validate and compile, and their templates give the code host's issue and commit
addresses."""

from __future__ import annotations

import json

import pytest

from server.knowledge.domain import reference_rules as rr

FIELDS = frozenset({"owner", "repo"})
CONTEXT = rr.MatchContext(container={"owner": "acme", "repo": "widgets"})
SHA = "0123456789abcdef0123456789abcdef01234567"


def test_every_rule_of_the_shipped_file_loads_in_order_with_a_unique_id() -> None:
    raw = json.loads(rr._DEFAULTS_FILE.read_text(encoding="utf-8"))["rules"]
    rules = rr.default_rules()
    ids = [r.id for r in rules]
    assert ids == [r["id"] for r in raw]
    assert len(ids) == len(set(ids))
    assert rr.default_rules() is rules


def test_a_shipped_rule_loads_by_id() -> None:
    r = rr.default_rule("closing_references")
    assert r.exclusions.line_start
    assert [o.type for o in r.output] == ["link"]


def test_an_unknown_id_raises_key_error_naming_the_shipped_ids() -> None:
    with pytest.raises(KeyError) as caught:
        rr.default_rule("x")
    for r in rr.default_rules():
        assert r.id in str(caught.value)


@pytest.mark.parametrize("r", rr.default_rules(), ids=lambda r: r.id)
def test_each_shipped_rule_compiles_with_the_container_fields(r: rr.ReferenceRule) -> None:
    c = rr.compile(r, context_fields=FIELDS)
    assert c.regex.programsize < rr.PROGRAM_SIZE_MAX
    assert set(c.fields) <= c.groups | FIELDS


@pytest.mark.parametrize(
    ("rule_id", "text", "address"),
    [
        ("closing_references", "Closes #12", "github://acme/widgets/issues/12"),
        ("closing_references", "Fixes Other/Repo#3", "github://other/repo/issues/3"),
        (
            "url_references",
            "https://github.com/Other/Repo/issues/4",
            "github://other/repo/issues/4",
        ),
        ("commit_references", SHA.upper(), f"github://acme/widgets/commit/{SHA}"),
        (
            "commit_references",
            f"https://github.com/Other/Repo/commit/{SHA}",
            f"github://other/repo/commit/{SHA}",
        ),
        ("commit_references", f"other/repo@{SHA}", f"github://other/repo/commit/{SHA}"),
    ],
)
def test_the_templates_give_the_issue_and_commit_addresses(
    rule_id: str, text: str, address: str
) -> None:
    c = rr.compile(rr.default_rule(rule_id), context_fields=FIELDS)
    res = rr.match(c, rr.prepare(text), CONTEXT, rr.Budget(500, 2_000))
    assert [m.address for m in res.matches] == [address]


def test_a_short_commit_hash_names_no_address() -> None:
    c = rr.compile(rr.default_rule("commit_references"), context_fields=FIELDS)
    res = rr.match(c, rr.prepare("landed in 0123456"), CONTEXT, rr.Budget(500, 2_000))
    assert res.matches == []
