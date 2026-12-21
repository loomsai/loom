"""code.reindex / code.calibrate handlers (ADMIN, audited)."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Literal

from server.code.api.models_ingest import (
    CodeCalibrateInput,
    CodeCalibrateOutput,
    CodeReindexInput,
    CodeReindexOutput,
)
from server.code.app.common import require_code_intel, resolve_code_identity
from server.code.domain.calibration_probes import Probes, Unit, sample_probes
from server.code.domain.index.repos import (
    INDEXED_ELSEWHERE,
    externally_indexed,
    repo_for_namespace,
)
from server.code.domain.index.state import CALIBRATION_SOURCE_KEY
from server.code.store.index import CodeRepo
from server.core.errors import NotFoundError, ValidationError, caller_text
from server.core.paths import CODE_CALIBRATION_PROBES
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.app.embedder_calibration import CalibrationResult

logger = logging.getLogger(__name__)

_PROBES_PATH = CODE_CALIBRATION_PROBES
# not a setting: below this many probes the distractors' 90th percentile rests on one
# or two pairs, and the fixed corpus is the better estimate
MIN_NAMESPACE_PROBES = 20


async def handle_code_reindex(input: CodeReindexInput) -> CodeReindexOutput:
    """Operator repair: move the git watermark (e.g. back N commits after a
    bad pass, or to a specific sha). The ingest worker re-walks from there;
    all writes are idempotent upserts, so re-walking is always safe. A
    namespace no repository entry indexes is refused: no ingest walks it. So is
    an entry another Loom instance indexes (`INDEXED_ELSEWHERE`): no ingest of
    this deployment walks it either."""
    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    if not input.git_head or len(input.git_head) != 40:
        raise ValidationError("git_head must be a full 40-char commit sha")
    cfg = repo_for_namespace(org, ns)
    if cfg is None:  # as code.refresh: not configured is a 404
        raise NotFoundError(
            f"namespace {org}/{ns} has no repository entry, so no ingest walks it; "
            "code.repos lists the indexed namespaces"
        )
    if externally_indexed(cfg):
        raise ValidationError(
            f"{org}/{ns} {INDEXED_ELSEWHERE}: its indexed commit moves only when that "
            "instance ships",
            code="INDEXED_ELSEWHERE",
        )
    repo = CodeRepo()
    previous = await repo.get_state(org, ns, "git_head")
    await repo.set_state(
        org,
        ns,
        "git_head",
        input.git_head,
        detail=f"code.reindex (was {previous[:12]})",
    )
    return CodeReindexOutput(previous_head=previous, new_head=input.git_head)


def _fixture_probes() -> Probes:
    """The fixed query/positive/distractor corpus, for a namespace too small to sample."""
    if not _PROBES_PATH.exists():
        raise ValidationError(f"probe corpus missing: {_PROBES_PATH}")
    probes = Probes()
    for line in _PROBES_PATH.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        probe = json.loads(line)
        q = str(probe["query"])
        probes.positives.append((q, str(probe["positive"])))
        if probe.get("distractor"):
            probes.distractors.append((q, str(probe["distractor"])))
    return probes


async def _namespace_probes(org: str, ns: str) -> Probes:
    """Probes sampled from the namespace's documented functions under the served
    embedding model, each text clipped as ingest clipped it before embedding. Raises
    `ValidationError` when the embedder cannot be built: the fixed corpus would need it
    too."""
    from server.code.app.index.embed_text import clip_for_embedding
    from server.embedding.embedder import get_embedder

    try:
        embedder = get_embedder()
        model = str(embedder.model_name)
    except Exception as e:  # any build failure means no probe can run
        logger.warning("code.calibrate: embedder unavailable: %s", e)
        raise ValidationError(f"embedder unavailable: {caller_text(e)}") from e
    size = settings.code_calibrate_probes
    repo = CodeRepo()
    # Most doc comments pass the query filter; five candidates per probe keep a
    # namespace with a few documented strata from running dry.
    documented = await repo.calibration_units(org, ns, model, limit=size * 5)
    if len(documented) < MIN_NAMESPACE_PROBES:
        return Probes()  # the fixed corpus is certain: the pool is not read
    pool = await repo.calibration_pool(org, ns, model, limit=size * 5)
    probes = sample_probes(
        ns,
        [
            Unit(r["path"], r["context_text"], r["doc"], r["name"], r["doc_lines"])
            for r in documented
        ],
        [Unit(r["path"], r["context_text"]) for r in pool],
        size=size,
    )

    async def clipped(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        texts = await clip_for_embedding([text for _, text in pairs], embedder)
        return [(q, text) for (q, _), text in zip(pairs, texts, strict=True)]

    probes.positives = await clipped(probes.positives)
    probes.distractors = await clipped(probes.distractors)
    return probes


async def handle_code_calibrate(input: CodeCalibrateInput) -> CodeCalibrateOutput:
    """Derive this namespace's calibration and persist it: the code-specific abstention
    thresholds and the confident-hit cosine at the top of the `retrieval_confidence`
    scale. The probes are the namespace's own documented functions (the doc comment's
    first paragraph as the query, the unit without it as the positive, a unit in another
    language or another directory two levels deep as the distractor, or in another file
    when every unit shares one language and directory); a namespace that yields fewer
    than `MIN_NAMESPACE_PROBES` probes with a distractor, or whose distractors score as
    close as most of its answers, is calibrated on the fixed corpus. Cosine
    distributions for code differ from prose, and from one repository to the next: the
    namespace must not inherit another corpus's gates."""
    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    return await calibrate_namespace(org, ns)


async def calibrate_namespace(org: str, ns: str) -> CodeCalibrateOutput:
    """Derive and persist one code namespace's calibration, for the handler (after its
    auth and identity) and the `code_calibration` worker (under the namespace's own
    customer). The probes are the namespace's own documented functions, or the fixed
    corpus when they yield fewer than `MIN_NAMESPACE_PROBES` probes with a distractor or
    their distractors' 90th percentile reaches their answers' 75th.
    Raises `ValidationError` when the probes are too few or the embedder cannot be
    probed; the stored row stays."""
    from server.memory.app.embedder_calibration import persist_namespace_calibration

    repo = CodeRepo()
    # The chunk stamp the probes are drawn at, read before them: a chunk stage that
    # converges during the calibration leaves a fixed-corpus row owed another try.
    chunks_at = await repo.get_state(org, ns, "extractor_stamp_chunk")
    probes = await _namespace_probes(org, ns)
    source: Literal["namespace", "fixture"] = "namespace"
    if len(probes.distractors) < MIN_NAMESPACE_PROBES:  # each comes with a positive
        probes, source = _fixture_probes(), "fixture"
    calibration = await _probe(probes)
    # Distractors as close as most answers (near-identical docs, a weak embedder): no
    # abstain the namespace's own probes give keeps its hits, so it takes the fixed corpus's.
    if source == "namespace" and calibration.distractor_p90 >= calibration.question_fact_p75:
        logger.info(
            "code.calibrate: %s/%s probes do not separate (distractor p90 %.3f >= answer "
            "p75 %.3f): calibrating on the fixed corpus",
            org,
            ns,
            calibration.distractor_p90,
            calibration.question_fact_p75,
        )
        probes, source = _fixture_probes(), "fixture"
        calibration = await _probe(probes)

    await persist_namespace_calibration(org, ns, calibration)
    # A namespace whose first index has written no chunk stamp yet records `unstamped`, so
    # the worker reads the row as fixed-corpus and tries it again once the index completes.
    recorded_source = (chunks_at or "unstamped") if source == "fixture" else "namespace"
    await repo.set_state(org, ns, CALIBRATION_SOURCE_KEY, recorded_source)
    return CodeCalibrateOutput(
        noise_floor=calibration.noise_floor,
        abstain_threshold=calibration.abstain_threshold,
        rerank_skip_above=calibration.rerank_skip_above,
        embedder_model=calibration.embedder_model,
        positives=len(probes.positives),
        distractors=len(probes.distractors),
        probe_source=source,
        strata=probes.strata,
    )


async def _probe(probes: Probes) -> CalibrationResult:
    """The embedder's calibration over `probes`; `ValidationError` when they are too few or
    the embedder cannot be probed."""
    from server.memory.app.embedder_calibration import calibrate_embedder

    positives, distractors = probes.positives, probes.distractors
    if len(positives) < 5 or len(distractors) < 3:
        raise ValidationError(
            f"probe corpus too small: {len(positives)} positives, "
            f"{len(distractors)} distractors (need >=5 / >=3)"
        )
    calibration = await calibrate_embedder(
        # code question->chunk pairs play both the paraphrase and the
        # question-fact roles: retrieval here IS query->code, there is no
        # separate paraphrase register.
        paraphrase_pairs=positives,
        distractor_pairs=distractors,
        question_fact_pairs=positives,
        paraphrase_pair_purpose="query_document",
        cap_at_answers=True,
    )
    if calibration is None:
        raise ValidationError(
            "calibration probe failed (fake embedder or provider error) — thresholds unchanged"
        )
    return calibration
