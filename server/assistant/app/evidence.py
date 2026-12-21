"""Validate citations against structured results delivered during this answer."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from typing import Any

from server.assistant.api.models import AssistantCitation
from server.assistant.app.tools import Receipt
from server.assistant.domain import support as rule
from server.assistant.domain.citation_fields import SNIPPET_CHARS, display_fields
from server.assistant.domain.citations import Citation, parse, section_path
from server.assistant.domain.quotes import quote_in
from server.llm.agent import CitationSpan
from server.observability.event_args import project_result
from server.operations.toolsets import ASSISTANT_CITABLE_OPS, ASSISTANT_NO_NAMESPACE_DATA_OPS

log = logging.getLogger(__name__)


def support(
    text: str,
    receipts: list[Receipt],
    citations: list[AssistantCitation],
    *,
    unknown_names: list[str] | None = None,
) -> str:
    rows = []
    for receipt in receipts:
        projected = project_result(receipt.result, op_name=receipt.op)
        rows.append(
            rule.CallRow(receipt.op, projected.get("out_found", ""), projected.get("out_hits", ""))
        )
    return rule.support_of(
        [rule.VERIFIED if c.verified else rule.UNREAD for c in citations],
        text=text,
        calls=rule.derive(rows),
        citable=ASSISTANT_CITABLE_OPS,
        no_data=ASSISTANT_NO_NAMESPACE_DATA_OPS,
        unknown_names=unknown_names,
    )


# Only structured result containers are walked. Text, snippets, arbitrary records
# and memory values cannot fabricate a second source by containing JSON or a citation.
_CONTAINERS = frozenset(
    {
        "results",
        "rows",
        "hits",
        "definitions",
        "memories",
        "sections",
        "listed",
        "lines",
        "memory",
        "document",
        "unit",
        "data",
    }
)


def _nodes(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for key in _CONTAINERS & value.keys():
            yield from _nodes(value[key])
    elif isinstance(value, list):
        for item in value:
            yield from _nodes(item)


def _matching_node(citation: Citation, receipt: Receipt) -> dict[str, Any] | None:
    """The item of `receipt`'s result that `citation` names, or None when it names none:
    the `memory.history` row of its version, the statement's result, the document a
    `knowledge.get` read, else the walked node (a memory, a search hit, a grep line, a
    code unit)."""
    result, op = receipt.result, receipt.op
    if citation.kind == "memory" and op == "memory.history":
        rows = result.get("rows")
        if receipt.arguments.get("memory_key") != citation.key or not isinstance(rows, list):
            return None
        return next(
            (
                row
                for row in rows
                if isinstance(row, dict)
                and "value" in row
                and row.get("redacted_at") is None
                and str(row.get("version_text") or row.get("version"))
                == citation.text.rsplit("@v", 1)[-1][:-1]
            ),
            None,
        )
    if citation.kind == "sql":
        ran = (
            op == "insights.query"
            and citation.sql.strip() == str(receipt.arguments.get("sql", "")).strip()
        )
        return result if ran else None
    for node in _nodes(result):
        if citation.kind == "memory" and op in (
            "memory.search",
            "memory.get",
            "memory.list",
            "memory.inspect",
        ):
            key = node.get("memory_key", node.get("key"))
            if op == "memory.get" and node is result and result.get("found"):
                key = key or result.get("canonical_key") or receipt.arguments.get("memory_key")
            version = node.get("version_text") or node.get("version")
            if key == citation.key and str(version) == citation.text.rsplit("@v", 1)[-1][:-1]:
                return node
        if citation.kind == "doc" and op in ("knowledge.search", "knowledge.get"):
            if op == "knowledge.get" and result.get("found") is not True:
                continue
            if node.get("source_uri", result.get("source_uri")) == citation.source_uri:
                if citation.revision and str(node.get("revision")) != citation.revision:
                    continue
                section = node.get("section", node.get("heading_path", ""))
                if isinstance(section, list):
                    section = " > ".join(map(str, section))
                if not citation.section or section_path(str(section)) == citation.section:
                    # A read's sections carry no fields of their document: its result does.
                    return result if op == "knowledge.get" else node
        # A grep line carries no section and no revision: it verifies a citation of the
        # document alone.
        if citation.kind == "doc" and op == "knowledge.grep":
            if (
                node.get("source_uri") == citation.source_uri
                and not citation.section
                and not citation.revision
            ):
                return node
        if citation.kind == "code" and op in ("code.symbol", "code.search"):
            if node.get("path") == citation.path:
                line = int(citation.text.rsplit(":", 1)[-1][:-1])
                start, end, body = node.get("start_line"), node.get("end_line"), node.get("body")
                # Cards and skeletons retain source bounds for code the answer did not read.
                if (
                    node.get("elided", False) is not False
                    or node.get("granularity", "unit") not in ("unit", "file")
                    or node.get("kind") == "class_skeleton"
                    or not isinstance(body, str)
                    or not body.strip()
                ):
                    continue
                if (
                    type(start) is int
                    and type(end) is int
                    and 0 < start <= line <= end
                    and len(body.splitlines()) == end - start + 1
                ):
                    return node
    return None


def _matched(citation: Citation, receipts: list[Receipt]) -> dict[str, Any] | None:
    """The display fields of the item `citation` names in the first receipt that holds
    one (`display_fields`); None when no receipt does."""
    for receipt in receipts:
        node = _matching_node(citation, receipt)
        if node is not None:
            return display_fields(receipt.op, node, receipt.result, receipt.arguments)
    return None


def _help(citation: Citation, receipts: list[Receipt]) -> tuple[str, str] | None:
    path = citation.path.removeprefix("docs/")
    candidates: dict[tuple[str, ...], str] = {}
    without_title: dict[tuple[str, ...], str] = {}
    for receipt in receipts:
        result = receipt.result
        if receipt.op != "help.get" or not result.get("found") or result.get("path") != path:
            continue
        if not isinstance(result.get("text"), str) or not result["text"].strip():
            continue
        if not citation.section:
            return path, ""
        nodes = [result]
        if (
            result.get("truncated") is False
            and not receipt.arguments.get("offset", 0)
            and not receipt.arguments.get("section")
            and not receipt.arguments.get("anchor")
        ):
            nodes.extend(result.get("sections", []))
        for node in nodes:
            section = section_path(str(node.get("section", "")))
            anchor = node.get("anchor")
            if section and isinstance(anchor, str) and anchor:
                candidates.setdefault(section, anchor)
                title = section_path(str(result.get("title", "")))
                if title and section[: len(title)] == title:
                    without_title.setdefault(section[len(title) :], anchor)
    exact = candidates.get(citation.section) or without_title.get(citation.section)
    if exact is not None:
        return path, exact
    matches = [
        anchor
        for section, anchor in candidates.items()
        if section[-len(citation.section) :] == citation.section
    ]
    return (path, matches[0]) if len(matches) == 1 else None


_UNREAD = "this answer did not read this source"
_NOT_QUOTED = "the cited text is not in what this answer read"


def _cited_text(span: CitationSpan) -> str | None:
    """The read text of the blocks the span cites, when it names the address of a result
    its request sent, a block range inside it, and text those blocks hold; else None."""
    result = span.result
    if (
        result is None
        or span.source != result.source
        or not 0 <= span.start_block < span.end_block <= len(result.blocks)
    ):
        return None
    cited = "".join(result.blocks[span.start_block : span.end_block])
    return cited if quote_in(span.cited_text, cited) else None


def verify(
    text: str, receipts: list[Receipt], spans: Sequence[CitationSpan] = (), *, run_id: str = ""
) -> list[AssistantCitation]:
    """Each citation in `text`, verified when one of `receipts` holds what it names, with
    the display fields of the item it matched; an unverified or help citation carries
    none.

    Each provider citation span in `spans` is checked as well. A span that fails marks the
    citation of its result's marker unverified, and one that names no result of its
    request adds an unverified `[doc:]` citation. A span that holds gives its citation
    the read text of the blocks it cites as its snippet, never the provider's quote,
    which only has to fold to a part of them."""
    failed: set[str] = set()
    quoted: dict[str, str] = {}
    for position, span in enumerate(spans):
        marker = span.result.marker if span.result else ""
        cited = _cited_text(span)
        if cited is None:
            log.debug("assistant citation span failed: run=%s index=%s", run_id, position)
            failed.add(marker)
        else:
            quoted.setdefault(marker, cited)
    out = []
    for citation in parse(text):
        help_source = _help(citation, receipts) if citation.kind == "help" else None
        fields = None if citation.kind == "help" else _matched(citation, receipts)
        unquoted = citation.text in failed
        if unquoted:
            fields = None
        elif fields is not None and citation.text in quoted:
            fields["snippet"] = _snippet(quoted[citation.text])
        verified = help_source is not None or fields is not None
        out.append(
            AssistantCitation(
                kind=citation.kind,
                text=citation.text,
                ref=help_source[0] if help_source else citation.ref,
                anchor=help_source[1] if help_source else "",
                verified=verified,
                reason="" if verified else (_NOT_QUOTED if unquoted else _UNREAD),
                **(fields or {}),
            )
        )
    if "" in failed:
        out.append(AssistantCitation(kind="doc", text="[doc:]", reason=_NOT_QUOTED))
    return out


def _snippet(cited: str) -> str:
    return " ".join(cited.split())[:SNIPPET_CHARS]
