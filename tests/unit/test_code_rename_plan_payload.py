"""The compact rename plan round-trips through the per-commit cache's JSON, refuses a
payload it did not write, and keeps one plan_id for every page of one build."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from server.code.domain.rename import limits
from server.code.domain.rename.plan import FilePlan, Plan, TargetInfo
from server.settings import CodeSettings

# A cached payload past the memo payload cap stays out of its ClickHouse row.
MEMO_PAYLOAD_CAP = CodeSettings.model_fields["code_search_memo_max_payload_bytes"].default

TARGET = TargetInfo(
    symbol_id="scip-python python pkg 1.0 `pkg.models`/Foo#",
    qualified_name="pkg.models::Foo",
    kind="class",
    site="pkg/models.py:1",
    tier="scip",
    scope="module",
    old_name="Foo",
    new_name="Account",
)


def _plan(**changes: Any) -> Plan:
    fields: dict[str, Any] = {
        "verdict": "review_unresolved",
        "causes": ("dynamic_dispatch", "mentions_capped"),
        "as_of": "ab" * 20,
        "target": TARGET,
        "files": (
            FilePlan(
                path="app/use.py",
                old_blob="1" * 40,
                new_blob="2" * 40,
                edits=((1, 23, 26, "Account"), (3, 7, 10, "Account"), (4, 1, 4, "Foo: Account")),
                diff_tokens=120,
                diff_chars=610,
            ),
            FilePlan(
                path="pkg/models.py",
                old_blob="3" * 40,
                new_blob="4" * 40,
                edits=((1, 6, 9, "Account"),),
                diff_tokens=40,
                diff_chars=220,
            ),
        ),
        "unresolved": (("app/run.py:2:x.save()", "dynamic_dispatch"),),
        "unresolved_count": 1,
        "mentions": ("README.md:4:Foo is the base class",),
        "mentions_count": 260,
        "candidates": (),
        "edits_count": 4,
    }
    return Plan(**(fields | changes))


def _through_json(plan: Plan) -> Plan:
    return Plan.from_payload(json.loads(json.dumps(plan.to_payload())))


def test_a_plan_round_trips_with_its_plan_id() -> None:
    plan = _plan()
    back = _through_json(plan)

    assert back == plan and back.plan_id == plan.plan_id
    assert len(plan.plan_id) == 16 and int(plan.plan_id, 16) >= 0
    for refusal in (
        _plan(verdict="unavailable", causes=("no_mirror",), files=(), target=None, edits_count=0),
        _plan(
            verdict="ambiguous",
            target=None,
            files=(),
            candidates=(("id1", "a.py:3", "a::save", "method"), ("id2", "b.py:9", "b::save", "")),
        ),
    ):
        assert _through_json(refusal) == refusal


def test_an_edit_replacement_is_stored_once_per_plan() -> None:
    payload = _plan().to_payload()

    assert payload["r"] == ["Account", "Foo: Account"]
    assert payload["f"][0][5] == [1, 23, 26, 0, 3, 7, 10, 0, 4, 1, 4, 1]


@pytest.mark.parametrize(
    "change",
    [
        {"as_of": "cd" * 20},
        {"target": dataclasses.replace(TARGET, new_name="Customer")},
        {"target": None},
        {"unresolved": (("app/run.py:2:x.save()", "weak_binding"),)},
        {"unresolved": ()},
    ],
)
def test_plan_id_changes_with_what_every_page_shares(change: dict[str, Any]) -> None:
    assert _plan(**change).plan_id != _plan().plan_id


@pytest.mark.parametrize(
    "file_change",
    [
        {"edits": ((1, 23, 26, "Account"), (3, 7, 10, "Account"))},
        {"edits": ((1, 23, 26, "Account"), (3, 8, 11, "Account"), (4, 1, 4, "Foo: Account"))},
        {"edits": ((1, 23, 26, "Acct"), (3, 7, 10, "Account"), (4, 1, 4, "Foo: Account"))},
        {"old_blob": "5" * 40},
        {"new_blob": "6" * 40},
        {"path": "app/used.py"},
    ],
)
def test_plan_id_changes_with_any_edit(file_change: dict[str, Any]) -> None:
    plan = _plan()
    files = (dataclasses.replace(plan.files[0], **file_change), *plan.files[1:])
    assert _plan(files=files).plan_id != plan.plan_id


def _corrupt(path: tuple[Any, ...], value: Any) -> dict[str, Any]:
    payload = json.loads(json.dumps(_plan().to_payload()))
    *parents, last = path
    holder = payload
    for key in parents:
        holder = holder[key]
    if value is KeyError:
        del holder[last]
    else:
        holder[last] = value
    return payload


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("v",), KeyError),
        (("v",), 3),
        (("v",), "new_verdict"),  # a verdict the reply's RenameVerdict does not have
        (("c",), "dynamic_dispatch"),  # a string is not a list of causes
        (("c", 0), None),
        (("c", 0), "new_cause"),  # a cause this build has no next step for
        (("c", 1), "crlf_file"),  # a reply cause is never stored
        (("t",), ["only", "three", "fields"]),
        (("t", 5), 1),
        (("t", 5), "new_scope"),  # a target scope the reply's RenameTarget does not have
        (("f", 0, 3), "120"),
        (("f", 0, 4), True),  # a bool is not a count
        (("f", 0, 4), -1),
        (("f", 0, 5), [1, 23, 26]),  # not whole edits
        (("f", 0, 5, 3), 2),  # no third replacement
        (("f", 0, 5, 3), -1),
        (("f", 0), ["app/use.py", "1" * 40]),
        (("r",), {"0": "Account"}),
        (("u", 0), ["app/run.py:2:x.save()"]),
        (("u", 0, 1), "new_cause"),
        (("uc",), 1.0),
        (("k",), [["id", "a.py:3", "a::save"]]),
        (("e",), None),
    ],
)
def test_a_payload_it_did_not_write_is_a_value_error(path: tuple[Any, ...], value: Any) -> None:
    with pytest.raises(
        ValueError, match="not a rename plan payload|expected|edits of|unpack|unknown"
    ):
        Plan.from_payload(_corrupt(path, value))


@pytest.mark.parametrize("payload", [[], "plan", {"v": "complete"}])
def test_a_payload_of_another_shape_is_a_value_error(payload: Any) -> None:
    with pytest.raises(ValueError):
        Plan.from_payload(payload)


def test_a_plan_at_every_cap_fits_a_cache_row() -> None:
    """200 files and 2,000 edits of a 200-character name, 200 unresolved sites and 200
    mentions with 100-character paths and line text cut to SITE_TEXT_MAX, and 20
    candidates with 256-character compiler ids."""
    new = "N" * 200
    path = "p" * 96 + "/{:03}"  # 100 characters
    text = "t" * limits.SITE_TEXT_MAX
    per_file = limits.MAX_EDITS // limits.MAX_EDIT_FILES
    files = tuple(
        FilePlan(
            path=path.format(n),
            old_blob=f"{n:040x}",
            new_blob=f"{n + 1:040x}",
            edits=tuple((99_000 + i, 120, 123, new) for i in range(per_file)),
            diff_tokens=8_000,
            diff_chars=48_000,
        )
        for n in range(limits.MAX_EDIT_FILES)
    )
    sites = [f"{path.format(n)}:99999:{text}" for n in range(limits.MAX_UNRESOLVED)]
    plan = _plan(
        target=dataclasses.replace(TARGET, qualified_name="q" * 300, new_name=new),
        files=files,
        unresolved=tuple((s, "override_family") for s in sites),
        unresolved_count=limits.MAX_UNRESOLVED,
        mentions=tuple(sites[: limits.MAX_MENTIONS]),
        candidates=tuple(
            ("s" * 256, f"{path.format(n)}:99999", "q" * 300, "method")
            for n in range(limits.MAX_CANDIDATES)
        ),
        edits_count=limits.MAX_EDITS,
    )

    size = len(json.dumps(plan.to_payload(), separators=(",", ":")).encode())

    assert sum(len(f.edits) for f in plan.files) == limits.MAX_EDITS
    assert size <= MEMO_PAYLOAD_CAP
    assert _through_json(plan) == plan
