"""code.setting_facts: one setting, the four places that
define it, one bounded round of keyed reads.

Declaration and tier from the settings files, the change history with the
release of each change (the history file parsed end to end from its
chunks, cached per process), whether `tests/clickhouse-test` randomizes it
in CI and with which sampler, and how many test files name it. A positive
control — the declaration of `LOOM_CODE_SETTING_CONTROL` (default
`max_threads`) — runs with every call: `not_a_setting` is claimed only when
the control found its own declaration in the same index.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable
from typing import Any, cast

from server.code.api.models_conventions import CodeSettingFactsOutput
from server.code.app.common import (
    new_trace_run_id,
    require_code_intel,
    resolve_code_identity,
    schedule_code_trace,
)
from server.code.app.spans import code_span, set_code_span_attributes
from server.code.domain.index import setting_facts as sf
from server.code.store.index import CodeRepo
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)

_history_cache: TtlCache[str, list[dict[str, Any]]] = TtlCache(
    600.0, name="code.history_chunks", maxsize=256
)


async def history_chunks(repo: CodeRepo, org: str, ns: str) -> list[dict[str, Any]]:
    """SettingsChangesHistory.cpp end to end, cached ten minutes per
    namespace; `code.conventions` reads the same parse."""
    key = f"{org}|{ns}"
    hit = _history_cache.get(key)
    if hit is not None:
        return hit
    rows = await repo.chunks_of_path(org, ns, sf.HISTORY_FILE)
    _history_cache.put(key, rows)
    return rows


async def _declaration(repo: CodeRepo, org: str, ns: str, name: str) -> sf.Declaration | None:
    """The DECLARE of `name` in any declaration file, else its MAKE_OBSOLETE."""
    # the primary form, and the alias form — `name` as the macro's last argument, right after
    # the flags word (a bare `, name)` matches every C++ call site in src/ and drowns the
    # declaration files); one read per declaration directory, gathered
    pattern = (
        r"DECLARE(_WITH_ALIAS)?\(\w+, "
        + name
        + r","
        + r"|, (0|IMPORTANT|BETA|EXPERIMENTAL), "
        + name
        + r"\)"
    )
    batches = await asyncio.gather(
        *(
            repo.grep_chunks(org, ns, pattern, regex=True, path_prefix=prefix, limit=6)
            for prefix in ("src/Core/", "src/Storages/MergeTree/")
        )
    )
    rows = [r for batch in batches for r in batch]
    for r in rows:
        path = str(r.get("path") or "")
        if path not in sf.DECLARATION_FILES:
            continue
        d = sf.parse_declaration(
            str(r.get("content") or ""), name, path=path, chunk_start=int(r.get("start_line") or 0)
        )
        if d is not None:
            return d
    rows = await repo.grep_chunks(
        org,
        ns,
        r"MAKE_OBSOLETE\(M, \w+, " + name + ",",
        regex=True,
        path_prefix="src/Core/",
        limit=4,
    )
    for r in rows:
        d = sf.parse_obsolete(
            str(r.get("content") or ""),
            name,
            path=str(r.get("path") or ""),
            chunk_start=int(r.get("start_line") or 0),
        )
        if d is not None:
            return d
    return None


async def _control(repo: CodeRepo, org: str, ns: str, probe: str) -> bool:
    """Whether the index holds the declaration of the control setting `probe`; False with
    no control configured, where the absence of a name proves nothing. A read that raises
    raises: the handler names it `control_unread`."""
    return bool(probe) and (await _declaration(repo, org, ns, probe)) is not None


async def handle_code_setting_facts(input: Any) -> Any:
    require_code_intel()
    started = time.monotonic()
    org, ns = resolve_code_identity(input.org, input.namespace)
    repo = CodeRepo()
    name = input.name.strip()
    facts = sf.Facts(name=name)
    if not sf.valid_name(name):
        return CodeSettingFactsOutput(name=name, verdict="not_a_setting", causes=["invalid_name"])
    probe = str(settings.code_setting_control)
    with code_span("setting_facts.reads", seeds=1):
        # each read, and what it answers when it fails
        reads: list[tuple[str, Awaitable[Any], Any]] = [
            ("control", _control(repo, org, ns, probe), False),
            ("declaration", _declaration(repo, org, ns, name), None),
            ("history", history_chunks(repo, org, ns), []),
            (
                "randomizer",
                repo.chunk_contains(org, ns, sf.RANDOMIZER_FILE, f'"{name}":', limit=4),
                [],
            ),
            ("tests", repo.grep_files(org, ns, name, path_prefix="tests/", limit=1), ([], 0)),
        ]
        gathered = await asyncio.gather(*(r[1] for r in reads), return_exceptions=True)
    got: list[Any] = []
    unread: list[str] = []
    for (read, _, default), g in zip(reads, gathered, strict=True):
        if isinstance(g, BaseException):
            degradations.partial("code_index", f"setting_{read}_unread", g)
            logger.info("setting_facts: %s read failed (open): %s", read, g)
            unread.append(read)
            g = default
        got.append(g)
    control_ok = got[0] is True
    facts.declaration = cast(sf.Declaration | None, got[1])
    facts.history = sf.parse_history(cast(list[dict[str, Any]], got[2]), name)
    facts.randomization = sf.parse_randomization(cast(list[dict[str, Any]], got[3]), name)
    facts.tests_total = int(cast(tuple[Any, int], got[4])[1] or 0)
    verdict, causes = sf.verdict_of(facts, control_ok=control_ok)
    if "control" in unread and "control_failed" in causes:
        # a control read that raised is no control that found nothing: a later read may run it
        causes = [c for c in causes if c != "control_failed"] + ["control_unread"]
    if "declaration" in unread:
        # an unread declaration is no absent one: the name may be a setting
        verdict = "unknown" if verdict == "not_a_setting" else verdict
        causes = [c for c in causes if c != "no_declaration"] + ["declaration_unread"]
    # an unread test count is named in `degraded` only
    causes += [f"{r}_unread" for r in unread if r in ("history", "randomizer")]
    trace_run_id = new_trace_run_id()
    schedule_code_trace(
        org=org,
        ns=ns,
        op="code.setting_facts",
        query=name,
        route="setting_facts",
        returned_ids=[],
        returned_paths=[facts.declaration.file] if facts.declaration else [],
        returned_scores=[],
        top_k=1,
        tokens_returned=0,
        abstain=verdict == "unknown",
        retrieval_risk="low",
        embedding_model="",
        started_monotonic=started,
        trace_run_id=trace_run_id,
        consumer=input.consumer,
        agent=input.agent,
        user_id=input.user_id,
        verdict=verdict,
    )
    set_code_span_attributes(
        route="setting_facts", results=int(verdict == "known"), consumer=input.consumer
    )
    return CodeSettingFactsOutput(
        name=name,
        verdict=verdict,
        causes=causes,
        declaration=facts.declaration.as_dict() if facts.declaration else {},
        tier=facts.declaration.tier if facts.declaration else "",
        history=[h.as_dict() for h in facts.history[: input.history_limit]],
        randomized_in_ci=facts.randomization.as_dict(),
        tests_total=facts.tests_total,
        control={"setting": probe, "ok": control_ok},
        trace_run_id=trace_run_id,
    )
