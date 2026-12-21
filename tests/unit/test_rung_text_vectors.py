"""`catalog_card.rung_text`, the one printed rung, against the vectors every client holds
to (`sdk/testdata/rung_text_vectors.json`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, get_args

import pytest

from server.knowledge.api.models_catalog import RungView
from server.knowledge.domain import modes
from server.knowledge.domain.catalog_card import rung_text

VECTORS: list[dict[str, Any]] = json.loads(
    (Path(__file__).resolve().parents[2] / "sdk/testdata/rung_text_vectors.json").read_text()
)


@pytest.mark.parametrize("row", VECTORS, ids=[r["text"] for r in VECTORS])
def test_a_rung_prints_its_vector_text_from_the_wire_and_the_domain(row: dict[str, Any]) -> None:
    assert rung_text(RungView(**row["rung"])) == row["text"]
    assert rung_text(modes.Rung(**row["rung"])) == row["text"]


def test_every_rung_on_the_ladder_has_a_vector() -> None:
    names = {row["rung"]["name"] for row in VECTORS}
    assert names == set(get_args(modes.RungName)) - {"delegated"}
    assert all(row["words"] for row in VECTORS)


def test_a_bounded_rung_without_its_bound_prints_its_name() -> None:
    assert rung_text(modes.Rung("cache")) == "cache"
    assert rung_text(modes.Rung("rolling")) == "rolling"
