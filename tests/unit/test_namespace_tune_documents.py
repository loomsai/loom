"""namespace.tune's document drafts: the window of the documents' main content class, and
an extractor route per format.

A chunking draft rests on the namespace's documents classed and cut again in process at
their class's window and at the proposed ones, in the serving embedder's tokens, by the
chunker each one's write path uses (a text document's text, an ingested one's stored
artifact); it is drafted only when the sample breaks the rule, and the sample is reported
either way. An extractor route is drafted only
for a format the jobs or the coverage name and another configured service declares, and
never shows a service's URL. Decision extraction has no instruction to draft. A section
that cannot be read is skipped, not raised. The statements run on clickhouse-local in
test_namespace_tune_documents_sql.py.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.api.models_namespace_tune import NamespaceTuneInput
from server.knowledge.app import tune
from server.knowledge.app.extractors import Service, endpoint_for
from server.knowledge.domain.chunking import TurnSpan, turn_spans
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.extract.artifact import Artifact, Block, Coverage
from server.settings import settings
from tests.unit.embedder_tokens import TokenEmbedder, set_windows
from tests.unit.withheld_copies import withhold

SECRET = "http://user:token@pdf-extractor:8080"
DEFAULT = "http://extractor:8790"


def _long_sections(uri: str, sections: int = 3, chars: int = 4000) -> dict[str, Any]:
    body = "\n\n".join(f"# Part {i}\n\n" + ("word " * (chars // 5)) for i in range(sections))
    return _row(uri, body)


def _row(uri: str, text: str, **kw: Any) -> dict[str, Any]:
    return {
        "source_uri": uri,
        "revision": 1,
        "title": "T",
        "description": "",
        "ingestion_id": "",
        "artifact_sha256": "",
        "doc_format": "markdown",
        "chars": len(text),
        "text": text,
        "metadata": "{}",
        "blob_content_type": "",
        "original_filename": "",
        **kw,
    }


class Docs:
    """Everything the document drafts read, as plain values a test changes."""

    def __init__(self) -> None:
        self.sample = [_long_sections(f"docs/{i}.md") for i in range(6)]
        self.live = 6
        self.limit: int | None = 8191
        # The serving embedder; None: a hosted one with a limit of `limit`, counting a token
        # per word.
        self.embedder: Any = None
        self.unavailable: list[dict[str, Any]] = []
        self.coverage: list[dict[str, Any]] = []
        self.services = [Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"markdown"}))]
        self.routes: dict[str, str] = {}
        # format, or (format, media type), -> the URL its sources go to; else the default.
        self.routed: dict[Any, str] = {}
        self.artifacts: dict[str, bytes] = {}
        self.fail: set[str] = set()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def reader(name: str, value: Any) -> Any:
            async def read(*a: Any, **k: Any) -> Any:
                if name in self.fail:
                    raise RuntimeError(f"{name} failed")
                return value()

            return read

        monkeypatch.setattr(
            tune.inspect_store,
            "document_groups",
            reader("documents", lambda: [{"live": self.live}]),
        )
        monkeypatch.setattr(
            tune.store,
            "document_writers",
            reader("writers", lambda: [{"agent": "sync", "rows": self.live, "total": 1}]),
        )
        monkeypatch.setattr(tune.store, "sample_documents", reader("sample", lambda: self.sample))
        monkeypatch.setattr(
            tune.inspect_store,
            "format_unavailable_sources",
            reader("jobs", lambda: self.unavailable),
        )
        monkeypatch.setattr(
            tune.inspect_store, "extraction_by_format", reader("coverage", lambda: self.coverage)
        )
        monkeypatch.setattr(
            tune.extractors, "configured_services", reader("services", lambda: self.services)
        )
        monkeypatch.setattr(tune, "_current_routes", reader("routes", lambda: self.routes))
        monkeypatch.setattr(
            tune.extractors,
            "endpoint_for",
            lambda fmt, media="": self.routed.get((fmt, media)) or self.routed.get(fmt, DEFAULT),
        )
        monkeypatch.setattr(tune, "_embedder", reader("embedder", self._embedder))

        async def locate(org: str, ns: str, sha: str) -> Any:
            data = self.artifacts.get(sha)
            return None if data is None else type("S", (), {"size": len(data), "location": ""})()

        async def read(org: str, ns: str, sha: str, *, stored: Any) -> Any:
            return self.artifacts.get(sha)

        monkeypatch.setattr(tune.blobs, "locate", locate)
        monkeypatch.setattr(tune.blobs, "read", read)
        set_windows(monkeypatch, 400, 0.82)
        monkeypatch.setattr(settings, "namespace_tune_document_sample", 50)

    def _embedder(self) -> Any:
        return self.embedder or SimpleNamespace(
            model_name="text-embedding-3-small",
            max_input_tokens=self.limit,
            count_tokens=TokenEmbedder().count_tokens,
        )


@pytest.fixture
def docs(monkeypatch: pytest.MonkeyPatch) -> Docs:
    d = Docs()
    d.install(monkeypatch)
    return d


async def _drafts(**kw: Any) -> tuple[Any, list[str]]:
    skipped: list[str] = []

    async def guarded(section: str, read: Any, default: Any) -> Any:
        try:
            return await read()
        except Exception as e:  # noqa: BLE001 — the handler's guard, as tests see it
            skipped.append(f"{section}: {type(e).__name__}")
            return default

    inp = NamespaceTuneInput(**{"org": "o", "namespace": "ns", **kw})
    return await tune.document_drafts(inp, guarded, skipped), skipped


def _target(out: Any, target: str) -> list[Any]:
    return [p for p in out.proposals if p.target == target]


@pytest.mark.asyncio
async def test_sections_cut_by_the_window_draft_a_larger_one_with_its_before_and_after(
    docs: Docs,
) -> None:
    out, skipped = await _drafts()
    (p,) = _target(out, "settings.knowledge_chunking")
    before, after = p.preview.before, p.preview.after
    # Every 800-word section is cut at 400 tokens; at 1200 none is.
    assert (before.content_class, before.window_tokens, before.stride_share) == ("prose", 400, 0.82)
    assert (before.sections, before.sections_cut) == (18, 18)
    assert before.max_input_tokens <= 400
    assert (after.content_class, after.window_tokens, after.sections_cut) == ("prose", 1200, 0)
    assert after.stride_share == 0.82 and after.max_input_tokens <= 1200
    assert out.chunking.current == before and out.chunking.documents == 6
    assert out.chunking.classes == {"prose": 6}
    assert out.chunking.cap == 50 and out.chunking.population == 6 and out.chunking.unread == 0
    assert after.chunks < before.chunks
    assert p.apply.op == "settings.set" and p.apply.via == "admin_route"
    assert p.apply.args == {"name": "knowledge_window_tokens_prose", "value": 1200, "expected": 400}
    assert p.apply_also == []
    assert (p.current, p.proposed) == (
        "knowledge_window_tokens_prose=400",
        "knowledge_window_tokens_prose=1200",
    )
    assert p.apply.required_role == "platform_admin" and p.effect == "future"
    assert p.evidence.supporting_count == 6 and p.evidence.counter_count == 0
    assert p.evidence.documents == [f"docs/{i}.md" for i in range(5)]
    assert (
        "every namespace" in p.scope
        and "rechunk command" in p.historical
        and any(r.startswith("loom rechunk") for r in p.refs)
        and {"settings.set knowledge_window_tokens_prose", "expected"} <= set(p.refs)
    )
    assert not any(r in p.historical + p.rationale + p.limits for r in p.refs)
    assert p.affected_agents == ["sync"] and p.affected_agents_total == 1
    # No document text leaves the draft.
    assert "word word" not in out.chunking.model_dump_json() + p.model_dump_json()
    assert tune.DECISIONS_SKIPPED in skipped


@pytest.mark.asyncio
async def test_the_class_with_the_most_documents_is_judged(docs: Docs) -> None:
    code = "\n".join(f"def f{i}(x):\n    return x + {i}\n" for i in range(40))
    docs.sample += [_row(f"src/m{i}.py", code, doc_format="text") for i in range(2)]
    out, _ = await _drafts()
    assert out.chunking.classes == {"prose": 6, "code": 2}
    assert out.chunking.current.content_class == "prose"
    (p,) = _target(out, "settings.knowledge_chunking")
    assert p.apply.args["name"] == "knowledge_window_tokens_prose"
    # The code documents are reported, not judged: the counter-evidence is the class's.
    assert p.evidence.counter_count == 0


@pytest.mark.asyncio
async def test_an_empty_sample_reports_nothing_and_drafts_nothing(docs: Docs) -> None:
    docs.sample = []
    out, skipped = await _drafts()
    assert out.chunking is None and not _target(out, "settings.knowledge_chunking")
    assert not [s for s in skipped if s.startswith("chunking")]


@pytest.mark.asyncio
async def test_a_withheld_copy_answers_as_a_missing_document(docs: Docs) -> None:
    """Fails when a draft's evidence names a copy of an assigned source nobody verified
    within the bound. Its counts are of what is stored, so they count the copy."""
    copy = withhold("o", "ns")
    docs.sample[0] = _long_sections(copy)
    other = "http://pdf-b:8080"
    docs.services = [
        Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"markdown"})),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["pdf"]', other, frozenset({"pdf"})),
    ]
    docs.unavailable = [{**_pdf_job(copy), "filename": "copy.pdf"}, _pdf_job("files/a.pdf")]
    docs.coverage = [{**_lossy_pdf(), "incomplete_uris": [copy, "files/lost.pdf"]}]
    out, _ = await _drafts()
    (chunking,) = _target(out, "settings.knowledge_chunking")
    assert chunking.evidence.supporting_count == 6
    assert chunking.evidence.documents == [f"docs/{i}.md" for i in range(1, 6)]
    (routes,) = _target(out, "settings.document_extractors_json")
    assert routes.evidence.supporting_count == 5
    assert sorted(routes.evidence.documents) == ["files/a.pdf", "files/lost.pdf"]


@pytest.mark.asyncio
async def test_no_draft_when_the_sections_fit(docs: Docs) -> None:
    docs.sample = [_long_sections(f"docs/{i}.md", chars=600) for i in range(6)]
    out, skipped = await _drafts()
    assert not out.proposals
    # The sample is the evidence that nothing needs changing.
    assert out.chunking.current.sections == 18 and out.chunking.current.sections_cut == 0
    assert not [s for s in skipped if s.startswith("chunking")]


@pytest.mark.asyncio
async def test_an_unknown_input_limit_drafts_no_larger_size_and_says_why(docs: Docs) -> None:
    docs.limit = None
    out, skipped = await _drafts()
    assert not out.proposals
    assert out.chunking.input_token_limit is None
    assert out.chunking.current.sections_cut == 18
    assert any(
        "input limit is not known" in s
        and s.startswith(
            "chunking: the prose window (settings.set knowledge_window_tokens_prose) cuts"
        )
        for s in skipped
    )


@pytest.mark.asyncio
async def test_too_few_documents_judge_no_section_rule(docs: Docs) -> None:
    docs.sample = docs.sample[:2]
    out, skipped = await _drafts()
    assert not out.proposals
    assert any(
        "fewer than the 5" in s
        and s.startswith(
            "chunking: the prose window (settings.set knowledge_window_tokens_prose) cuts"
        )
        for s in skipped
    )


@pytest.mark.asyncio
async def test_a_window_at_the_embedders_bound_is_measured_there_and_drafts_nothing(
    docs: Docs,
) -> None:
    # A 300-token limit bounds a window at 270: the 400-token setting is measured there,
    # the largest window allowed, so no section is cut by it.
    docs.limit = 300
    out, skipped = await _drafts()
    assert not _target(out, "settings.knowledge_chunking")
    cur = out.chunking.current
    assert cur.window_tokens == 270 and 0 < cur.max_input_tokens <= 270
    assert cur.sections == 18 and cur.sections_cut == 0
    assert not [s for s in skipped if s.startswith("chunking")]


@pytest.mark.asyncio
async def test_windows_are_counted_by_the_embedders_own_tokenizer(docs: Docs) -> None:
    """Fails when the sample is counted with cl100k rather than the embedder's count: a
    run of dots is a token or two there, and a token per dot here, so each section of
    about 1,300 tokens is cut into windows."""
    dotted = ("word " + "." * 20 + " ") * 60
    docs.sample = [
        _row(f"docs/{i}.md", "\n\n".join(f"# Part {j}\n\n{dotted}" for j in range(3)))
        for i in range(6)
    ]
    docs.embedder = TokenEmbedder(limit=800)
    out, _ = await _drafts()
    assert out.chunking.input_token_limit == 800
    cur = out.chunking.current
    assert cur.sections_cut == cur.sections == 18
    assert 300 < cur.max_input_tokens <= 400
    (p,) = _target(out, "settings.knowledge_chunking")
    # The largest window the embedder allows, 720, is the first that keeps none whole.
    assert "token-test-embedder" in p.rationale and p.preview.after.window_tokens <= 720


@pytest.mark.asyncio
async def test_an_ingested_document_is_cut_from_its_stored_artifact(docs: Docs) -> None:
    blocks = tuple(Block(id=f"b{i}", type="sql_statement", text=f"SELECT {i};") for i in range(30))
    artifact = Artifact("sql", "ref", "1", blocks, Coverage("statements", 30, 30))
    docs.artifacts["a" * 64] = artifact.to_json()
    docs.sample = [
        _row("files/q.sql", "", ingestion_id="j1", artifact_sha256="a" * 64, doc_format="sql"),
        _row("files/gone.sql", "", ingestion_id="j2", artifact_sha256="b" * 64, doc_format="sql"),
    ]
    out, _ = await _drafts()
    # One chunk per statement, as knowledge.ingest cut them; none cut by the window.
    assert out.chunking.current.chunks == 30 and out.chunking.current.sections_cut == 0
    assert out.chunking.classes == {"code": 1}
    assert out.chunking.documents == 1 and out.chunking.unread == 1
    assert not out.proposals


@pytest.mark.asyncio
async def test_a_text_too_long_to_sample_is_counted_unread(docs: Docs) -> None:
    docs.sample.append(_row("docs/huge.md", "", chars=tune.MAX_DOCUMENT_CHARS + 1))
    out, _ = await _drafts()
    assert out.chunking.documents == 6 and out.chunking.unread == 1


@pytest.mark.asyncio
async def test_as_many_documents_as_the_rule_needs_load_at_the_per_document_bound() -> None:
    n = tune.MIN_SAMPLE_DOCUMENTS
    rows = [_row(f"docs/{i}.md", "x" * tune.MAX_DOCUMENT_CHARS) for i in range(n)]
    docs, unread = await tune._load("o", "ns", rows)
    assert (len(docs), unread) == (n, 0)


@pytest.mark.asyncio
async def test_a_format_no_service_takes_drafts_a_route_to_one_that_declares_it(
    docs: Docs,
) -> None:
    docs.sample = []
    docs.live = 0
    docs.routes = {"docx": SECRET}
    docs.services.append(
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["docx"]', SECRET, frozenset({"docx", "pdf"}))
    )
    docs.unavailable = [
        {
            "source_uri": f"files/{i}.pdf",
            "filename": f"{i}.pdf",
            "content_type": "",
            "declared_format": "",
            "ingestion_id": f"j{i}",
        }
        for i in range(3)
    ]
    out, skipped = await _drafts()
    (p,) = out.proposals
    assert p.target == "settings.document_extractors_json"
    assert p.apply.via == "environment" and p.apply.args_complete is False
    routes = p.apply.args["LOOM_DOCUMENT_EXTRACTORS_JSON"]
    assert routes == {
        "docx": "<as set>",
        "pdf": '<the URL LOOM_DOCUMENT_EXTRACTORS_JSON["docx"] names>',
    }
    assert p.evidence.finding_codes == ["extractor_unavailable"]
    assert p.evidence.supporting_count == 3 and p.evidence.documents[0] == "files/0.pdf"
    assert p.refs == [
        "format_unavailable",
        "LOOM_DOCUMENT_EXTRACTORS_JSON",
        "current",
        "POST /v1/knowledge.upload",
        "knowledge.ingest",
        "knowledge.inspect",
    ]
    # The rationale names each service by its setting, as a URL is never shown; the rest
    # says the exact names in words.
    text = p.historical + p.limits + p.apply.guard
    assert not any(r in text for r in p.refs if not r.isalpha())
    # A service's URL can carry a credential: it is never shown.
    assert "token" not in p.model_dump_json() and "pdf-extractor" not in p.model_dump_json()
    # No document: no chunk sample and no decision line.
    assert out.chunking is None and tune.DECISIONS_SKIPPED not in skipped


@pytest.mark.asyncio
async def test_a_format_no_configured_service_declares_is_said_not_invented(
    docs: Docs,
) -> None:
    docs.unavailable = [
        {
            "source_uri": "files/a.pdf",
            "filename": "a.pdf",
            "content_type": "",
            "declared_format": "",
            "ingestion_id": "j1",
        }
    ]
    out, skipped = await _drafts(sample_limit=1)
    assert not _target(out, "settings.document_extractors_json")
    assert any(
        s.startswith("extractor.pdf:") and "no configured extractor declares pdf" in s
        for s in skipped
    )


@pytest.mark.asyncio
async def test_an_audio_file_no_transcriber_takes_is_said_by_its_own_code(docs: Docs) -> None:
    """Its format is its row's, so a job with no file name to read it by groups too."""
    docs.unavailable = [
        {
            "source_uri": "files/call",
            "filename": "",
            "content_type": "",
            "declared_format": "audio",
            "ingestion_id": "j1",
        }
    ]
    out, skipped = await _drafts(sample_limit=1)
    assert not _target(out, "settings.document_extractors_json")
    assert any(
        s.startswith("extractor.audio:")
        and "(no_extractor)" in s
        and "no configured extractor declares audio" in s
        for s in skipped
    )


@pytest.mark.asyncio
async def test_a_format_the_routed_service_declares_now_is_not_drafted(docs: Docs) -> None:
    docs.services = [Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"pdf"}))]
    docs.unavailable = [
        {
            "source_uri": "files/a.pdf",
            "filename": "a",
            "content_type": "application/pdf",
            "declared_format": "",
            "ingestion_id": "j1",
        }
    ]
    out, skipped = await _drafts()
    assert not _target(out, "settings.document_extractors_json")
    # A note tells the reader to act: its exact names follow in parentheses.
    assert any(
        "declares pdf now" in s and "(format_unavailable)" in s and "knowledge.ingest)" in s
        for s in skipped
    )


@pytest.mark.asyncio
async def test_lost_structure_drafts_another_declaring_service_or_says_none(docs: Docs) -> None:
    docs.coverage = [
        {
            "doc_format": "sql",
            "documents": 5,
            "incomplete": 2,
            "incomplete_uris": ["files/a.sql", "files/b.sql"],
            "lost": ["sql_structure"],
            "incomplete_types": [""],
            "complete_types": [""],
        },
        {
            "doc_format": "toml",
            "documents": 3,
            "incomplete": 0,
            "incomplete_uris": [],
            "lost": [],
            "incomplete_types": [],
            "complete_types": [""],
        },
    ]
    out, skipped = await _drafts()
    assert not _target(out, "settings.document_extractors_json")
    assert any(
        "extractor.sql: 2 of 5 documents extracted lost SQL structure (sql_structure)" in s
        and "no other configured extractor" in s
        for s in skipped
    )
    # The toml documents lost nothing: no line about them.
    assert not [s for s in skipped if s.startswith("extractor.toml")]

    docs.services.append(
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["sql"]', SECRET, frozenset({"sql"}))
    )
    docs.routed = {"sql": DEFAULT}
    out, _ = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    assert p.evidence.finding_codes == ["extraction_incomplete"]
    assert p.evidence.supporting_count == 2 and p.evidence.counter_count == 3
    assert p.evidence.documents == ["files/a.sql", "files/b.sql"]
    assert "what it keeps" in p.limits


@pytest.mark.asyncio
async def test_an_unread_section_is_skipped_not_raised(docs: Docs) -> None:
    docs.fail = {"sample", "jobs", "services", "documents"}
    docs.unavailable = []
    out, skipped = await _drafts()
    assert not out.proposals and out.chunking is None
    assert "chunking: RuntimeError" in skipped and "extractor.jobs: RuntimeError" in skipped
    # The population read is named apart from the whole section's guard (`documents`).
    assert "documents.population: RuntimeError" in skipped


@pytest.mark.asyncio
async def test_the_handler_names_each_document_draft_by_its_value(
    docs: Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.identity.app import namespace_tune

    async def nothing(*a: Any, **k: Any) -> None:
        raise RuntimeError("not read here")

    for name in ("writing_agents", "plain_tags", "key_prefixes"):
        monkeypatch.setattr(namespace_tune.store, name, nothing)
    for name in (
        "handle_namespace_audit",
        "handle_namespace_list_categories",
        "handle_namespace_guide_get",
    ):
        monkeypatch.setattr(namespace_tune, name, nothing)

    async def policy(org: str, ns: str) -> Any:
        from server.memory.app.extraction_policy import CallerPolicy

        return CallerPolicy(None, "the caller reads no extraction rules", "")

    monkeypatch.setattr(namespace_tune.extraction_policy, "for_caller", policy)
    inp = NamespaceTuneInput(org="o", namespace="ns")
    first = await namespace_tune.handle_namespace_tune(inp)
    again = await namespace_tune.handle_namespace_tune(inp)
    (p,) = first.proposals
    assert p.id and p.id == again.proposals[0].id
    assert first.chunking is not None and first.chunking.current.sections_cut == 18


def _two_paragraph_sections(uri: str, sha: str, docs: Docs) -> dict[str, Any]:
    """An ingested document of three sections, each a heading and two paragraphs of 150
    characters: at size 0 each paragraph is a chunk of its own."""
    blocks: list[Block] = []
    for s in range(3):
        head = f"h{s}"
        blocks.append(Block(id=head, type="heading", text=f"Part {s}", depth=1))
        blocks += [
            Block(
                id=f"p{s}{p}",
                type="paragraph",
                text="word " * 30,
                parent=head,
                section_path=(f"Part {s}",),
            )
            for p in range(2)
        ]
    artifact = Artifact("markdown", "ref", "1", tuple(blocks), Coverage("lines", 9, 9))
    docs.artifacts[sha] = artifact.to_json()
    return _row(uri, "", ingestion_id="j", artifact_sha256=sha)


@pytest.mark.asyncio
async def test_the_smallest_window_still_drafts_a_larger_one(
    docs: Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 32 tokens cuts every 30-word paragraph with its context, and the first candidate
    # that packs both paragraphs of a section keeps each section whole.
    set_windows(monkeypatch, 32)
    docs.sample = [_two_paragraph_sections(f"docs/{i}.md", f"{i}" * 64, docs) for i in range(5)]
    out, _ = await _drafts()
    (p,) = _target(out, "settings.knowledge_chunking")
    assert p.preview.before.window_tokens == 32 and p.preview.before.sections_cut == 15
    assert p.preview.after.window_tokens == 96 and p.preview.after.sections_cut == 0


@pytest.mark.asyncio
async def test_the_sample_stops_loading_at_its_total_budget(
    docs: Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tune, "MAX_SAMPLE_CHARS", 3 * 12_100)
    out, _ = await _drafts()
    # Each document is about 12,100 characters: three fit, the other three are unread.
    assert out.chunking.documents == 3 and out.chunking.unread == 3
    assert out.chunking.load_cap == 3 * 12_100


@pytest.mark.asyncio
async def test_two_unreachable_extractors_are_read_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time

    import httpx

    from server.knowledge.app import extractors

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    monkeypatch.setattr(extractors, "transport", httpx.MockTransport(slow))
    monkeypatch.setattr(extractors, "_declared", {})
    monkeypatch.setattr(settings, "document_extractor_url", "http://one:8790")
    monkeypatch.setattr(settings, "document_extractors_json", '{"pdf": "http://two:8790"}')
    started = time.monotonic()
    services = await extractors.configured_services(timeout_s=0.5)
    # Read together: the whole read takes one timeout, not one per service.
    assert time.monotonic() - started < 0.9
    assert [(s.setting, s.formats) for s in services] == [
        ("LOOM_DOCUMENT_EXTRACTOR_URL", None),
        ('LOOM_DOCUMENT_EXTRACTORS_JSON["pdf"]', None),
    ]


@pytest.mark.asyncio
async def test_each_candidate_window_is_tried_once(
    docs: Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    tried: list[int] = []
    measure = tune._measure

    def counting(d: Any, cls: Any, budget: int, *a: Any) -> Any:
        tried.append(budget)
        return measure(d, cls, budget, *a)

    monkeypatch.setattr(tune, "_measure", counting)
    set_windows(monkeypatch, 100)
    # Sections no candidate keeps whole: every one is tried, each once, nearest first,
    # each a multiple of 16 tokens.
    out, skipped = await _drafts()
    assert tried == [100, 144, 192, 288, 400]
    assert any("none of the windows tried (144, 192, 288, 400 tokens)" in s for s in skipped)


@pytest.mark.asyncio
async def test_a_media_type_route_is_the_service_a_source_goes_to(
    docs: Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The media type's route sends application/pdf sources to a service that does not
    # declare pdf; the default one does, and takes a pdf named by its extension alone.
    monkeypatch.setattr(tune.extractors, "endpoint_for", endpoint_for)
    monkeypatch.setattr(settings, "document_extractor_url", DEFAULT)
    monkeypatch.setattr(settings, "document_extractors_json", f'{{"application/pdf": "{SECRET}"}}')
    docs.routes = {"application/pdf": SECRET}
    docs.services = [
        Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"pdf"})),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["application/pdf"]', SECRET, frozenset()),
    ]
    docs.unavailable = [
        {
            "source_uri": "files/a.pdf",
            "filename": "a.pdf",
            "content_type": "application/pdf",
            "declared_format": "",
            "ingestion_id": "j1",
        },
        {
            "source_uri": "files/b.pdf",
            "filename": "b.pdf",
            "content_type": "",
            "declared_format": "",
            "ingestion_id": "j2",
        },
    ]
    out, skipped = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    # A format's own route wins over the media type's: pdf goes to the default service.
    assert p.apply.args["LOOM_DOCUMENT_EXTRACTORS_JSON"] == {
        "application/pdf": "<as set>",
        "pdf": "<the URL LOOM_DOCUMENT_EXTRACTOR_URL names>",
    }
    assert p.evidence.supporting_count == 1 and p.evidence.documents == ["files/a.pdf"]
    assert 'LOOM_DOCUMENT_EXTRACTORS_JSON["application/pdf"], which does not declare it' in (
        p.rationale
    )
    assert "wins over a media-type route" in p.limits
    # The source the default service takes now is ingested again, not rerouted.
    assert any(
        s.startswith("extractor.pdf: 1 source failed because no extractor took the format")
        and "declares pdf now" in s
        for s in skipped
    ), skipped


def _pdf_job(uri: str, media: str = "") -> dict[str, Any]:
    return {
        "source_uri": uri,
        "filename": uri.rsplit("/", 1)[-1],
        "content_type": media,
        "declared_format": "",
        "ingestion_id": "j",
    }


def _lossy_pdf(
    incomplete: int = 3,
    documents: int = 10,
    incomplete_types: tuple[str, ...] = ("",),
    complete_types: tuple[str, ...] = ("",),
) -> dict[str, Any]:
    """pdf extractions, `incomplete` of `documents` lost page_text, with the media types
    of the originals behind the incomplete and the complete ones."""
    return {
        "doc_format": "pdf",
        "documents": documents,
        "incomplete": incomplete,
        "incomplete_uris": [f"files/lost{i}.pdf" for i in range(incomplete)],
        "lost": ["page_text"],
        "incomplete_types": list(incomplete_types),
        "complete_types": list(complete_types),
    }


@pytest.mark.asyncio
async def test_a_format_whose_failed_sources_work_now_is_still_judged_on_its_extractions(
    docs: Docs,
) -> None:
    other = "http://pdf-b:8080"
    docs.services = [
        Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"pdf"})),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["pdf"]', other, frozenset({"pdf"})),
    ]
    docs.unavailable = [_pdf_job("files/a.pdf")]
    docs.coverage = [_lossy_pdf()]
    out, skipped = await _drafts()
    assert any("declares pdf now" in s for s in skipped)
    (p,) = _target(out, "settings.document_extractors_json")
    assert p.evidence.finding_codes == ["extraction_incomplete"]
    assert p.evidence.supporting_count == 3
    assert p.apply.args["LOOM_DOCUMENT_EXTRACTORS_JSON"]["pdf"] == (
        '<the URL LOOM_DOCUMENT_EXTRACTORS_JSON["pdf"] names>'
    )


@pytest.mark.asyncio
async def test_a_route_for_failed_sources_avoids_the_service_that_lost_structure(
    docs: Docs,
) -> None:
    # Failed sources go to a service that does not declare pdf; the default one declares
    # it but extracted the documents that lost page_text; a third declares it too.
    down, third = "http://down:8080", "http://pdf-c:8080"
    docs.routed = {("pdf", "application/pdf"): down}
    docs.services = [
        Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"pdf"})),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["pdf"]', down, frozenset()),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["docx"]', third, frozenset({"pdf", "docx"})),
    ]
    docs.unavailable = [_pdf_job("files/a.pdf", "application/pdf")]
    # Every extraction lost page_text, each the default service's (no media type).
    docs.coverage = [_lossy_pdf(documents=3, complete_types=())]
    out, _ = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    assert p.apply.args["LOOM_DOCUMENT_EXTRACTORS_JSON"]["pdf"] == (
        '<the URL LOOM_DOCUMENT_EXTRACTORS_JSON["docx"] names>'
    )
    # The route answers both: the failed source and the incomplete extractions.
    assert p.evidence.finding_codes == ["extractor_unavailable", "extraction_incomplete"]
    assert p.evidence.supporting_count == 4


@pytest.mark.asyncio
async def test_a_route_for_failed_sources_keeps_the_service_a_media_type_route_reaches(
    docs: Docs,
) -> None:
    # pdf named by its extension goes to the default service, which does not declare it;
    # application/pdf sources go to A, which does; C, routed for csv, declares pdf too.
    a, c = "http://pdf-a:8080", "http://csv-c:8080"
    docs.routes = {"text/csv": c, "application/pdf": a}
    docs.services = [
        Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"markdown"})),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["text/csv"]', c, frozenset({"csv", "pdf"})),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["application/pdf"]', a, frozenset({"pdf"})),
    ]
    docs.unavailable = [_pdf_job("files/a.pdf")]
    out, _ = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    # Routing pdf to C would move the application/pdf sources that work on A.
    assert p.apply.args["LOOM_DOCUMENT_EXTRACTORS_JSON"]["pdf"] == (
        '<the URL LOOM_DOCUMENT_EXTRACTORS_JSON["application/pdf"] names>'
    )


@pytest.mark.asyncio
async def test_a_route_to_the_service_that_lost_structure_says_it_answers_only_the_failures(
    docs: Docs,
) -> None:
    down = "http://down:8080"
    docs.routed = {("pdf", "application/pdf"): down}
    docs.services = [
        Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"pdf"})),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["pdf"]', down, frozenset()),
    ]
    docs.unavailable = [_pdf_job("files/a.pdf", "application/pdf")]
    docs.coverage = [_lossy_pdf()]
    out, skipped = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    # The only service that declares pdf made the incomplete extractions: the route
    # answers the failed source alone, and says so.
    assert p.evidence.finding_codes == ["extractor_unavailable"]
    assert p.evidence.supporting_count == 1
    assert any(
        s.startswith("extractor.pdf: 3 of 10 documents extracted lost page text (page_text)")
        and "the route drafted for its failed sources goes to" in s
        for s in skipped
    ), skipped


@pytest.mark.asyncio
async def test_incomplete_extractions_go_to_the_service_that_extracts_the_rest_whole(
    docs: Docs,
) -> None:
    # application/pdf originals go to W, which extracted them whole; the rest go to the
    # default service, which made the incomplete ones. Both declare pdf.
    w = "http://pdf-w:8080"
    docs.routed = {("pdf", "application/pdf"): w}
    docs.services = [
        Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"pdf"})),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["application/pdf"]', w, frozenset({"pdf"})),
    ]
    docs.coverage = [_lossy_pdf(incomplete_types=("",), complete_types=("application/pdf",))]
    out, _ = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    assert p.apply.args["LOOM_DOCUMENT_EXTRACTORS_JSON"]["pdf"] == (
        '<the URL LOOM_DOCUMENT_EXTRACTORS_JSON["application/pdf"] names>'
    )
    assert p.evidence.finding_codes == ["extraction_incomplete"]
    # Nothing that extracts whole moves: W's sources stay on W.
    assert "extracts whole now" not in p.rationale
    # The rationale says the lost capability in words; its code rides `refs`.
    assert "lost page text" in p.rationale and "page_text" in p.refs
    # No source failed: the code for one is not listed.
    assert "format_unavailable" not in p.refs
    assert "page_text" not in p.rationale


@pytest.mark.asyncio
async def test_failed_sources_go_to_a_service_that_extracts_the_format_whole(
    docs: Docs,
) -> None:
    # The default service extracts pdf whole; application/pdf sources fail on X, which a
    # media-type route sends them to and which does not declare pdf. T declares pdf too.
    x, t = "http://x:8080", "http://pdf-t:8080"
    docs.routed = {("pdf", "application/pdf"): x}
    docs.routes = {"application/pdf": x}
    services = [
        Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"pdf"})),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["application/pdf"]', x, frozenset()),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["docx"]', t, frozenset({"pdf", "docx"})),
    ]
    docs.services = services
    docs.unavailable = [_pdf_job("files/a.pdf", "application/pdf")]
    whole = _lossy_pdf(incomplete=0, documents=7, complete_types=("",))
    docs.coverage = [whole]
    out, _ = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    assert p.apply.args["LOOM_DOCUMENT_EXTRACTORS_JSON"]["pdf"] == (
        "<the URL LOOM_DOCUMENT_EXTRACTOR_URL names>"
    )
    # It answers the failed source; there is no incomplete extraction to answer.
    assert p.evidence.finding_codes == ["extractor_unavailable"]
    assert p.evidence.documents == ["files/a.pdf"]
    assert "extracts whole now" not in p.rationale


@pytest.mark.asyncio
async def test_a_route_off_a_service_that_extracts_some_whole_names_what_it_moves(
    docs: Docs,
) -> None:
    # The default service extracted some pdfs whole and the rest incomplete; only T, which
    # made none of them, can answer the incomplete ones, so the whole ones move to T too.
    t = "http://pdf-t:8080"
    docs.services = [
        Service("LOOM_DOCUMENT_EXTRACTOR_URL", DEFAULT, frozenset({"pdf"})),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["docx"]', t, frozenset({"pdf", "docx"})),
    ]
    docs.coverage = [_lossy_pdf(incomplete_types=("",), complete_types=("",))]
    out, _ = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    assert p.apply.args["LOOM_DOCUMENT_EXTRACTORS_JSON"]["pdf"] == (
        '<the URL LOOM_DOCUMENT_EXTRACTORS_JSON["docx"] names>'
    )
    assert (
        "The route also sends there the pdf sources LOOM_DOCUMENT_EXTRACTOR_URL extracts "
        "whole now." in p.rationale
    )


@pytest.mark.asyncio
async def test_a_format_no_extractor_is_configured_for_says_so(docs: Docs) -> None:
    # No default URL and no route for pdf: its sources go to no service.
    t = "http://pdf-t:8080"
    docs.routed = {"pdf": ""}
    docs.services = [
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["docx"]', t, frozenset({"pdf", "docx"})),
    ]
    docs.unavailable = [_pdf_job("files/a.pdf")]
    docs.coverage = [_lossy_pdf(incomplete=0, complete_types=("",))]
    out, _ = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    assert "no extractor is configured for it" in p.rationale
    assert "no service" not in p.rationale


@pytest.mark.asyncio
async def test_failed_sources_with_and_without_an_extractor_are_told_apart(docs: Docs) -> None:
    # No default URL; application/pdf goes to X, which does not declare pdf, and a pdf of
    # another media type goes to no service.
    x, t = "http://x:8080", "http://pdf-t:8080"
    docs.routed = {("pdf", "application/pdf"): x, "pdf": ""}
    docs.services = [
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["application/pdf"]', x, frozenset()),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["docx"]', t, frozenset({"pdf", "docx"})),
    ]
    docs.unavailable = [
        _pdf_job("files/a.pdf", "application/pdf"),
        _pdf_job("files/b.pdf", "application/octet-stream"),
    ]
    out, _ = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    assert (
        "pdf: 2 sources failed because no extractor took the format; 1 goes to "
        'LOOM_DOCUMENT_EXTRACTORS_JSON["application/pdf"], which does not declare it; '
        "1 has no extractor configured;" in p.rationale
    ), p.rationale


async def test_failed_sources_of_two_routed_services_take_a_plural_verb(docs: Docs) -> None:
    # Two media types of pdf go to two services, neither of which declares pdf.
    x, y, t = "http://x:8080", "http://y:8080", "http://pdf-t:8080"
    docs.routed = {("pdf", "application/pdf"): x, ("pdf", "application/x-pdf"): y, "pdf": ""}
    docs.services = [
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["application/pdf"]', x, frozenset()),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["application/x-pdf"]', y, frozenset()),
        Service('LOOM_DOCUMENT_EXTRACTORS_JSON["docx"]', t, frozenset({"pdf", "docx"})),
    ]
    docs.unavailable = [
        _pdf_job("files/a.pdf", "application/pdf"),
        _pdf_job("files/b.pdf", "application/x-pdf"),
    ]
    out, _ = await _drafts()
    (p,) = _target(out, "settings.document_extractors_json")
    assert "which do not declare it" in p.rationale, p.rationale


def test_the_page_says_each_lost_capability_in_the_servers_words() -> None:
    import re
    from pathlib import Path

    page = Path(__file__).parents[2] / "frontend/src/views/assistant/DocumentInspection.tsx"
    body = page.read_text(encoding="utf-8").split("const CAPABILITY_WORDS", 1)[1].split("};", 1)[0]
    words = dict(re.findall(r'(\w+): "([^"]+)"', body))
    assert words == tune._CAPABILITY_WORDS


def _chat(uri: str) -> tuple[dict[str, Any], TurnMap]:
    """A sampled chat's row and its turn map: ten turns of two speakers."""
    text, turns = "", []
    for i, who in enumerate(["ana", "ben"] * 5):
        text += "\n\n" if text else ""
        line = f"{who}: " + "word " * 60
        turns.append(
            Turn(i + 1, who, -1, None, None, None, len(text), len(text) + len(line), "", None)
        )
        text += line
    tm = TurnMap("chat", "slack_thread", None, "turn", None, "", "", (), tuple(turns), (), False)
    return _row(uri, text, metadata='{"source_kind": "slack"}'), tm


def _cut_turns(monkeypatch: pytest.MonkeyPatch) -> list[tuple[TurnSpan, ...]]:
    """The turns each text document of the draft is cut with."""
    seen: list[tuple[TurnSpan, ...]] = []
    real = tune.chunk_document

    def cut(text: str, **kw: Any) -> Any:
        seen.append(tuple(kw.get("turns", ())))
        return real(text, **kw)

    monkeypatch.setattr(tune, "chunk_document", cut)
    return seen


async def test_sampled_chats_are_cut_at_their_turns_read_in_one_read(
    docs: Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    chats = [_chat(f"slack://c/{i}") for i in range(5)]
    docs.sample = [row for row, _ in chats] + [_long_sections("docs/a.md")]
    reads: list[list[tuple[str, int]]] = []

    async def turn_maps(org: str, ns: str, pairs: list[tuple[str, int]]) -> Any:
        reads.append(list(pairs))
        return {(row["source_uri"], 1): tm for row, tm in chats}

    monkeypatch.setattr(tune.discussion_reads, "turn_maps", turn_maps)
    seen = _cut_turns(monkeypatch)
    out, skipped = await _drafts()
    assert reads == [[(f"slack://c/{i}", 1) for i in range(5)]]
    assert not [s for s in skipped if s.startswith("chunking")]
    assert out.chunking.classes == {"chat": 5, "prose": 1}
    # The chats are the class judged, and every cut of one (the same text, so the same
    # turns) snaps to its turns.
    assert seen and set(seen) == {turn_spans(chats[0][1])}


async def test_an_unread_turn_map_cuts_the_chats_unsnapped_and_says_so(
    docs: Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs.sample = [_chat(f"slack://c/{i}")[0] for i in range(5)]

    async def turn_maps(*_: Any) -> Any:
        raise RuntimeError("the turn maps are not readable")

    monkeypatch.setattr(tune.discussion_reads, "turn_maps", turn_maps)
    seen = _cut_turns(monkeypatch)
    out, skipped = await _drafts()
    assert [s for s in skipped if s.startswith("chunking")] == ["chunking.turns: RuntimeError"]
    assert out.chunking.classes == {"chat": 5} and seen and not any(seen)


async def test_an_uploaded_transcript_is_cut_from_its_rendered_text_at_its_turns(
    docs: Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    row, chat = _chat("files/standup.vtt")
    tm = replace(chat, kind="meeting", item_type="meeting_transcript")
    # Its stored artifact: a paragraph block per turn, which renders back to its text.
    blocks = tuple(Block(f"b{i}", "paragraph", p) for i, p in enumerate(row["text"].split("\n\n")))
    docs.artifacts["c" * 64] = Artifact(
        "transcript", "ref", "1", blocks, Coverage("turns", 10, 10)
    ).to_json()
    docs.sample = [
        {
            **row,
            "text": "",
            "metadata": '{"ingested_format": "transcript"}',
            "ingestion_id": "j1",
            "artifact_sha256": "c" * 64,
            "doc_format": "transcript",
        }
    ]
    reads: list[list[tuple[str, int]]] = []

    async def turn_maps(org: str, ns: str, pairs: list[tuple[str, int]]) -> Any:
        reads.append(list(pairs))
        return {("files/standup.vtt", 1): tm}

    monkeypatch.setattr(tune.discussion_reads, "turn_maps", turn_maps)
    monkeypatch.setattr(tune, "chunk_artifact", None)  # its write never cuts the artifact
    seen = _cut_turns(monkeypatch)
    out, _ = await _drafts()
    assert reads == [[("files/standup.vtt", 1)]]
    assert out.chunking.classes == {"transcript": 1} and out.chunking.documents == 1
    assert seen and set(seen) == {turn_spans(tm)}
