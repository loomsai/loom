"""`parse_artifact` refuses hidden-text attrs out of contract (HD2): `hidden_text` on a
heading, an unknown reason, a place over the bound, a mark that is not an object of
`reason` and `place`, and an `attrs.hidden_checked` that is not a boolean."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from loom_extractor import extract
from server.knowledge.domain.extract import InvalidArtifact, parse_artifact

PAGE = (
    b"<html><body><h1>Title</h1><p>Visible.</p>"
    b'<p style="display:none">Hidden.</p><p>After.</p></body></html>'
)


def _reference() -> dict[str, Any]:
    d: dict[str, Any] = json.loads(extract(PAGE, "page.html").to_json())
    return d


def _parse(d: dict[str, Any]) -> Any:
    return parse_artifact(json.dumps(d).encode(), fmt="html", max_bytes=1 << 22)


def test_the_reference_output_is_accepted_with_its_marks() -> None:
    a = _parse(_reference())
    assert a.attrs["hidden_checked"] is True
    (marked,) = [b for b in a.blocks if "hidden_text" in b.attrs]
    assert marked.text == "Hidden."
    assert marked.attrs["hidden_text"] == {"reason": "display_none", "place": "line 1"}


def _hidden(d: dict[str, Any]) -> dict[str, Any]:
    (b,) = [b for b in d["blocks"] if "hidden_text" in (b.get("attrs") or {})]
    return b


def _on_heading(d: dict[str, Any]) -> None:
    d["blocks"][0]["attrs"] = {"hidden_text": {"reason": "vanish", "place": "line 1"}}


@pytest.mark.parametrize(
    ("change", "field"),
    [
        pytest.param(_on_heading, "blocks[0].attrs.hidden_text", id="heading"),
        pytest.param(
            lambda d: _hidden(d)["attrs"]["hidden_text"].update(reason="hidden_slide"),
            "attrs.hidden_text.reason",
            id="labelled reason",
        ),
        pytest.param(
            lambda d: _hidden(d)["attrs"]["hidden_text"].update(reason="nope"),
            "attrs.hidden_text.reason",
            id="unknown reason",
        ),
        pytest.param(
            lambda d: _hidden(d)["attrs"]["hidden_text"].update(place="x" * 201),
            "attrs.hidden_text.place",
            id="long place",
        ),
        pytest.param(
            lambda d: _hidden(d)["attrs"].update(hidden_text="display_none"),
            "attrs.hidden_text",
            id="not an object",
        ),
        pytest.param(
            lambda d: _hidden(d)["attrs"]["hidden_text"].update(extra=1),
            "attrs.hidden_text",
            id="extra key",
        ),
        pytest.param(
            lambda d: d["attrs"].update(hidden_checked="yes"),
            "artifact.attrs.hidden_checked",
            id="checked not a boolean",
        ),
    ],
)
def test_out_of_contract_hidden_attrs_are_refused(
    change: Callable[[dict[str, Any]], None], field: str
) -> None:
    d = _reference()
    change(d)
    with pytest.raises(InvalidArtifact) as refused:
        _parse(d)
    assert field in str(refused.value)
