"""Build a summary page from two documents, see it marked when one of them changes, and
rebuild it.

    LOOM_BASE_URL=https://loom.example LOOM_API_KEY=… LOOM_ORG=acme python built_from_page.py

Registers a throwaway namespace (`py-example-*`), adds two source documents, asks
`knowledge.synthesize` for a summary of both and stores it with `derived_from`: each
source and the revision the summary read, taken from `cited_chunks` (a chunk that
predates revisions reads 0, so the source's revision comes from `knowledge.get`).
`expected_revision: 0` stores the page only when nothing is live at its address. It then
revises one source, reads the page's `stale_sections` and `derived_from`, and rebuilds
the page over the revision it read, naming the new source revision, which clears the
mark. It deletes every document before it exits, and exits 1 when a check fails.

`knowledge.synthesize` needs a model provider on the server; without one it abstains
and the example stops there.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from typing import Any

from loom import Agent, LoomError

SOURCES = {
    "kb/refunds.md": (
        "Refund policy",
        "# Refund policy\n\nUnopened items can be returned within 30 days for a full refund.\n",
    ),
    "kb/shipping.md": (
        "Shipping times",
        "# Shipping times\n\nDomestic orders arrive in 3 to 5 business days.\n",
    ),
}
REVISED = "# Refund policy\n\nUnopened items can be returned within 14 days for a full refund.\n"
PAGE = "kb/customer-faq.md"
TASK = "Write a short customer FAQ from these documents."


async def sources_read(bot: Agent, cited: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`derived_from` for a page built from `SOURCES`: the revision each source was read
    at, from the cited chunks, or from the source itself when a chunk names none."""
    seen = {c["source_uri"]: c.get("revision", 0) for c in cited}
    out = []
    for uri in SOURCES:
        revision = seen.get(uri, 0)
        if not revision:
            doc = await bot.knowledge.get(uri)
            revision = doc["revision"] if doc and doc["found"] else 0
        out.append({"source_uri": uri, "revision": revision})
    return out


async def build(bot: Agent, *, expected_revision: int) -> dict[str, Any] | None:
    """Synthesize the page and store it over `expected_revision`; None when the model
    abstained."""
    summary = await bot.knowledge.synthesize(list(SOURCES), TASK)
    if summary.get("abstain"):
        print(f"synthesize abstained: {summary.get('abstain_reason')}")
        return None
    return await bot.knowledge.upsert(
        summary["answer"],
        source_uri=PAGE,
        title="Customer FAQ",
        expected_revision=expected_revision,
        derived_from=await sources_read(bot, summary.get("cited_chunks", [])),
    )


async def run(bot: Agent) -> list[str]:
    failures: list[str] = []
    for uri, (title, text) in SOURCES.items():
        await bot.knowledge.add(text, source_uri=uri, title=title)

    first = await build(bot, expected_revision=0)
    if first is None:
        return ["the page was not built"]
    if first.get("outcome") != "published":
        failures.append(f"first build: outcome {first.get('outcome')!r}")

    await bot.knowledge.upsert(REVISED, source_uri="kb/refunds.md", title="Refund policy")
    page = await bot.knowledge.get(PAGE)
    assert page is not None
    marks = [m for m in page.get("stale_sections") or [] if m.get("cause") == "source"]
    changed = [s for s in page.get("derived_from") or [] if s["state"] != "live"]
    print(f"page revision {page['revision']}: {len(marks)} source mark(s)")
    for s in changed:
        print(f"  {s['source_uri']}: {s['state']}, was {s['revision']}, now {s['revision_now']}")
    if not marks or [s["source_uri"] for s in changed] != ["kb/refunds.md"]:
        failures.append("the revised source did not mark the page")

    rebuilt = await build(bot, expected_revision=page["revision"])
    if rebuilt is None:
        return [*failures, "the page was not rebuilt"]
    if not rebuilt.get("marks_cleared"):
        failures.append("the rebuild cleared no mark")
    after = await bot.knowledge.get(PAGE)
    if after is None or any(s["state"] != "live" for s in after.get("derived_from") or []):
        failures.append("a source still reads changed after the rebuild")
    return failures


async def main() -> int:
    org = os.environ.get("LOOM_ORG", "dev")
    namespace = os.environ.get("LOOM_NAMESPACE") or f"py-example-{secrets.token_hex(3)}"
    async with Agent(org, namespace, "docs-assistant") as bot:
        # A throwaway namespace. Registering one that already exists takes its admin,
        # so a refusal here means it is there already.
        try:
            await bot.call(
                "namespace.register", {"owner_email": "example@loom.test", "kind": "bench"}
            )
        except LoomError:
            pass
        try:
            failures = await run(bot)
        finally:
            await bot.knowledge.bulk_delete([*SOURCES, PAGE])

    for failure in failures:
        print(f"FAIL: {failure}")
    print("all checks passed" if not failures else f"{len(failures)} check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
