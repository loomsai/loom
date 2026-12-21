"""Which knowledge.list filters combine with `delimiter` and with `deleted_only`: the
fields that refuse each, the fields that combine with it, and the refusal the handler
answers before any read.

A change that adds a knowledge.list field puts it in `list_filters.DELIMITER_EXCLUSIVE`,
with a sample value in `_NON_DEFAULT`, or in `_COMBINES`; and in
`list_filters.DELETED_ONLY_EXCLUSIVE` (a sample in `_NON_DEFAULT` or `_COMBINING_SAMPLE`)
or `list_filters.DELETED_ONLY_COMPATIBLE`."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import KnowledgeListInput, KnowledgeListOutput
from server.knowledge.app import deleted_documents, document_reads, list_directory
from server.knowledge.domain import list_filters

# The knowledge.list fields that combine with `delimiter` and with every other filter.
_COMBINES = frozenset(
    {
        "org",
        "namespace",
        "namespaces",
        "tags",
        "tags_every",
        "tags_none",
        "since",
        "until",
        "uri_prefix",
        "include_superseded",
        "exclude_replaced",
        "limit",
        "cursor",
        "fields",
        "delimiter",
        "reply_chars",
    }
)
# A value other than the default of each field of DELIMITER_EXCLUSIVE.
_NON_DEFAULT: dict[str, Any] = {
    "order": "recent",
    "property_equals": {"status": "accepted"},
    "stale": True,
    "mine": True,
    "repo": "widgets",
    "holds_hidden_text": True,
    "hidden_not_checked": True,
    "has_open_draft": True,
    "my_drafts": True,
    "protected": True,
    "cause": "decision",
    "rests_on": "decision:0123456789abcdef",
}
# A value other than the default of each field of `_COMBINES` that `deleted_only` refuses.
_COMBINING_SAMPLE: dict[str, Any] = {
    "include_superseded": True,
    "delimiter": "/",
    "namespaces": ["other"],
    "tags": ["specs"],
    "tags_every": True,
    "tags_none": ["draft"],
    "since": "2026-01-01T00:00:00Z",
    "until": "2026-02-01T00:00:00Z",
    "exclude_replaced": True,
}
LISTED = KnowledgeListOutput(rows=[])


def _input(**fields: Any) -> KnowledgeListInput:
    return KnowledgeListInput(org="acme", namespace="team", **fields)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Which listing each call reached: the folder or the list by time, neither reading."""
    reached: list[str] = []

    async def folder(input: KnowledgeListInput) -> KnowledgeListOutput:
        reached.append("folder")
        return LISTED

    async def by_time(input: KnowledgeListInput) -> Any:
        reached.append("by_time")
        raise AssertionError("not a folder listing")

    async def no_read(*_: Any, **__: Any) -> Any:
        raise AssertionError("read before the request was refused")

    async def deleted(input: KnowledgeListInput) -> KnowledgeListOutput:
        reached.append("deleted")
        return LISTED

    monkeypatch.setattr(list_directory, "list_directory", folder)
    monkeypatch.setattr(deleted_documents, "list_deleted", deleted)
    monkeypatch.setattr(document_reads, "checked_knowledge_list", by_time)
    monkeypatch.setattr(list_directory, "readable_namespaces", no_read)
    return reached


async def _refusal(input: KnowledgeListInput) -> ValidationError:
    with pytest.raises(ValidationError) as raised:
        await document_reads.handle_knowledge_list(input)
    return raised.value


async def test_delimiter_refuses_a_non_default_order(reads: list[str]) -> None:
    assert list_filters.combination_fault({"delimiter", "order"}) == ("delimiter", "order")
    err = await _refusal(_input(delimiter="/", order="recent"))
    assert (err.code, err.message, err.extra) == (
        "VALIDATION_FAILED",
        "delimiter does not combine with order: send one of them",
        {"reason": "filter_combination", "fields": ["delimiter", "order"]},
    )
    assert reads == []


async def test_an_explicit_default_order_combines_with_delimiter(reads: list[str]) -> None:
    out = await document_reads.handle_knowledge_list(_input(delimiter="/", order="ingested"))
    assert out is LISTED and reads == ["folder"]


@pytest.mark.parametrize("field", list_filters.DELIMITER_EXCLUSIVE)
async def test_every_delimiter_exclusive_field_refuses_with_delimiter(
    reads: list[str], field: str
) -> None:
    if field not in _NON_DEFAULT:
        pytest.fail(f"{field} has no sample in _NON_DEFAULT")
    err = await _refusal(_input(delimiter="/", **{field: _NON_DEFAULT[field]}))
    assert err.extra == {"reason": "filter_combination", "fields": ["delimiter", field]}
    assert reads == []


def test_every_list_field_is_classified_for_delimiter() -> None:
    # `deleted_only` is a listing of its own: classified for it below, and refused with
    # `delimiter` as one of its exclusive fields.
    fields = set(KnowledgeListInput.model_fields) - {"deleted_only"}
    exclusive = set(list_filters.DELIMITER_EXCLUSIVE)
    assert not exclusive & _COMBINES
    assert fields == exclusive | _COMBINES, (
        f"unclassified: {sorted(fields - exclusive - _COMBINES)}; "
        f"not a field: {sorted((exclusive | _COMBINES) - fields)}"
    )


async def test_two_uri_prefixes_refuse_delimiter(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_read(*_: Any, **__: Any) -> Any:
        raise AssertionError("read before the request was refused")

    monkeypatch.setattr(list_directory, "readable_namespaces", no_read)
    err = await _refusal(_input(delimiter="/", uri_prefix=["docs/", "notes/"]))
    assert (err.message, err.extra) == (
        "delimiter lists one folder: send at most one uri_prefix",
        {"reason": "filter_combination", "fields": ["delimiter", "uri_prefix"]},
    )


async def test_without_delimiter_nothing_is_refused(reads: list[str]) -> None:
    for field, value in _NON_DEFAULT.items():
        assert list_filters.combination_fault({field}) is None
        with pytest.raises(AssertionError, match="not a folder listing"):
            await document_reads.handle_knowledge_list(_input(**{field: value}))
    assert reads == ["by_time"] * len(_NON_DEFAULT)


def test_every_list_field_is_classified_for_deleted_only() -> None:
    fields = set(KnowledgeListInput.model_fields)
    exclusive = set(list_filters.DELETED_ONLY_EXCLUSIVE)
    compatible = set(list_filters.DELETED_ONLY_COMPATIBLE)
    assert not exclusive & compatible
    assert fields == exclusive | compatible, (
        f"unclassified: {sorted(fields - exclusive - compatible)}; "
        f"not a field: {sorted((exclusive | compatible) - fields)}"
    )


@pytest.mark.parametrize("field", list_filters.DELETED_ONLY_EXCLUSIVE)
async def test_every_deleted_only_exclusive_field_refuses_with_it(
    reads: list[str], field: str
) -> None:
    samples = {**_NON_DEFAULT, **_COMBINING_SAMPLE}
    if field not in samples:
        pytest.fail(f"{field} has no sample in _NON_DEFAULT or _COMBINING_SAMPLE")
    err = await _refusal(_input(deleted_only=True, **{field: samples[field]}))
    assert err.code == "VALIDATION_FAILED"
    assert err.extra == {"reason": "filter_combination", "fields": ["deleted_only", field]}
    assert reads == []


async def test_deleted_only_lists_with_its_compatible_fields(reads: list[str]) -> None:
    out = await document_reads.handle_knowledge_list(
        _input(deleted_only=True, uri_prefix=["docs/"], limit=10, fields=["title"])
    )
    assert out is LISTED and reads == ["deleted"]
