"""Update-stage audit: what did each supersession actually do to the fact?

A memory system can be scored at three operations — extraction, updating,
question answering — and the hallucinations that reach the answer are often
introduced while the store is *updated*, not while it is read. Loom measures extraction (Memory
Integrity / False Memory Rate, `bench/memory_integrity.py`)
and answering (every ask bench); this measures the updating stage.

This audit reads the versions of the same identity key from
`loom.memory_versions` (which keeps every version) and has a judge
label what the newer value did to the older one:

  restates    same fact, same content — the write was redundant
  extends     same fact, more detail, nothing removed or changed
  narrows     same fact, detail dropped — an omission the reader will now miss
  corrects    same fact, a value changed (date, number, name)
  contradicts incompatible statements about the same thing, no signal which is right
  unrelated   a different fact under the same key — the key was reused

The *false-supersession rate* is `unrelated + restates`: the versions that
should not have replaced anything (a reuse buries a fact; a restatement is a
row with no information). `narrows` is the omission rate. `corrects` and
`contradicts` are the pairs the temporal and conflict work should be looking at.
Both rates are null (printed `n/a`) when no pair was labelled: a namespace whose
keys were never rewritten has no rate, not a rate of zero.

The audit pairs versions of one key. A value retired behind another key
(`superseded_by`) is not a pair and is not audited.

A stored row is one session's row of a key, and a change of its status (flagged,
retired, returned to active) writes a version with the same text. A version
with the text of the previous version of its own stored row is a *re-version*:
nothing replaced anything. A session that writes its own row again with the
text it already holds, after another session wrote the key, is also a
re-version (`superseded>active` when its row had been retired) and is not rated
as a return to the earlier value. A re-version is found against its own row, not
its neighbour, because a row retired by a later session's write gets its retired
version after that write. It is counted apart by its status move
(`active>conflicted`, or `none` when the status did not change), is never sent
to the judge, is neither side of a rated pair and is in neither rate. The rates
are over the pairs of the other versions, in order: those between two stored
rows, and a row's own versions when the text changed. `--sample` draws from
those pairs; every re-version is counted.

    OPENAI_API_KEY=... python bench/supersession_audit.py --org <org> \\
        --namespace <namespace> --days 7 --sample 200 --out /tmp/audit.json

`--namespace` repeats: one audit over several namespaces. `audit()` is the same
run as a function; `bench/pi_llm.py --audit-out` calls it on the namespaces it
minted, before it erases them.

Reads ClickHouse through `server.core.ch` (the server's own `.env`, run from the
repo root), read-only. Pure core (`pair_versions`, `summarize`) tested in
`bench/test_supersession_audit.py`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LABELS = ("restates", "extends", "narrows", "corrects", "contradicts", "unrelated")
FALSE_SUPERSESSION = ("unrelated", "restates")
DEFAULT_JUDGE = "gpt-4o-mini"

JUDGE_SYSTEM = (
    "You audit updates to a memory store. You are shown the OLDER and the NEWER "
    "value stored under the same key. Reply with exactly one word:\n"
    "restates — same fact, same content (wording may differ)\n"
    "extends — same fact with added detail; nothing removed or changed\n"
    "narrows — same fact with detail removed; nothing added or changed\n"
    "corrects — same fact, but a value changed (a date, number, name, state)\n"
    "contradicts — the two make incompatible claims about the same thing and neither "
    "is marked as the update\n"
    "unrelated — a different fact; the key was reused for something else\n"
    "One word, lowercase, nothing else."
)


@dataclass
class VersionPair:
    namespace: str
    memory_key: str
    older_version: int
    newer_version: int
    older_value: str
    newer_value: str
    older_at: str = ""
    newer_at: str = ""
    label: str = ""
    # Both versions belong to one stored row: the same session beside the key.
    same_row: bool = False
    older_status: str = ""
    newer_status: str = ""

    @property
    def reversion(self) -> bool:
        """Two versions of one stored row with one text: a status change or another
        re-version, not one value replacing another."""
        return self.same_row and _identical(self)

    @property
    def move(self) -> str:
        if self.older_status == self.newer_status:
            return "none"
        return f"{self.older_status}>{self.newer_status}"


@dataclass
class Summary:
    pairs: int  # the labelled pairs: what both rates divide by
    labels: Counter = field(default_factory=Counter)
    rated: int = 0  # every pair that is not a re-version, labelled or not
    reversions: Counter = field(default_factory=Counter)  # re-versions by status move

    # Both rates are None when no pair was labelled: there is nothing to rate.
    @property
    def false_supersession_rate(self) -> float | None:
        return sum(self.labels[k] for k in FALSE_SUPERSESSION) / self.pairs if self.pairs else None

    @property
    def omission_rate(self) -> float | None:
        return self.labels["narrows"] / self.pairs if self.pairs else None


def _pct(rate: float | None) -> str:
    return "n/a" if rate is None else f"{100 * rate:.1f}%"


def _pair(
    ident: tuple[str, ...], older: dict[str, Any], newer: dict[str, Any], *, same_row: bool
) -> VersionPair:
    return VersionPair(
        namespace=ident[0],
        memory_key=ident[3],
        older_version=int(older.get("version") or 0),
        newer_version=int(newer.get("version") or 0),
        older_value=str(older.get("value") or ""),
        newer_value=str(newer.get("value") or ""),
        older_at=str(older.get("created_at") or ""),
        newer_at=str(newer.get("created_at") or ""),
        same_row=same_row,
        older_status=str(older.get("status") or ""),
        newer_status=str(newer.get("status") or ""),
    )


def pair_versions(rows: list[dict[str, Any]]) -> list[VersionPair]:
    """(older, newer) version pairs per key. The identity is
    (namespace, agent, user_id, memory_key) — NOT the session: a supersession
    in loom is a later session writing the same key,
    and the versions table keeps one row per (session, version), so the same
    key's history spans sessions. Ordered by `version` (the write clock).
    `rows` carry namespace, agent, user_id, session_id, memory_key, version,
    value, status, created_at; order and duplicates do not matter. A key with
    one version yields nothing.

    Each version is first compared with the previous version of its own stored
    row (its session's row of the key), not with its neighbour: a row retired by
    a later session's write gets its retired version after that write. With the
    same text it is a re-version of that row (`VersionPair.reversion`) and is
    neither side of a rated pair. The other versions are paired in order.
    Identical values of two sessions' rows are kept: they are the `restates`
    the audit exists to count."""
    by_key: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for r in rows:
        ident = (
            str(r.get("namespace") or ""),
            str(r.get("agent") or ""),
            str(r.get("user_id") or ""),
            str(r.get("memory_key") or ""),
        )
        by_key.setdefault(ident, []).append(r)
    out: list[VersionPair] = []
    for ident, vs in by_key.items():
        seen: dict[int, dict[str, Any]] = {}
        for r in vs:
            seen[int(r.get("version") or 0)] = r  # last write per version wins
        row_head: dict[str, dict[str, Any]] = {}  # each stored row's newest version so far
        value: dict[str, Any] | None = None  # the newest version that is not a re-version
        for v in sorted(seen):
            r = seen[v]
            session = str(r.get("session_id") or "")
            own = row_head.get(session)
            row_head[session] = r
            if own is not None:
                copy = _pair(ident, own, r, same_row=True)
                if copy.reversion:
                    out.append(copy)
                    continue
            if value is not None:
                same_row = session == str(value.get("session_id") or "")
                out.append(_pair(ident, value, r, same_row=same_row))
            value = r
    return out


def parse_label(text: str) -> str:
    t = (text or "").strip().lower().split()
    return t[0].strip(".,") if t and t[0].strip(".,") in LABELS else ""


def summarize(pairs: list[VersionPair]) -> Summary:
    rated = [p for p in pairs if not p.reversion]
    labelled = [p for p in rated if p.label]
    s = Summary(pairs=len(labelled), rated=len(rated))
    for p in labelled:
        s.labels[p.label] += 1
    for p in pairs:
        if p.reversion:
            s.reversions[p.move] += 1
    return s


def _identical(p: VersionPair) -> bool:
    return p.older_value.strip() == p.newer_value.strip()


async def _judge(
    client: Any, *, api_key: str, model: str, p: VersionPair, usage: dict[str, int]
) -> str:
    if _identical(p):
        return "restates"  # no call for a byte-identical pair
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 4,
        "messages": [
            {"role": "system", "content": JUDGE_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"OLDER (v{p.older_version}):\n{p.older_value[:1500]}\n\n"
                    f"NEWER (v{p.newer_version}):\n{p.newer_value[:1500]}\n\n"
                    "Label:"
                ),
            },
        ],
    }
    url = os.environ.get("BENCH_OPENAI_CHAT_URL", "https://api.openai.com/v1/chat/completions")
    resp = await client.post(
        url, json=body, headers={"Authorization": f"Bearer {api_key}"}, timeout=60.0
    )
    resp.raise_for_status()
    data = resp.json()
    u = data.get("usage") or {}
    usage["tin"] += int(u.get("prompt_tokens") or 0)
    usage["tout"] += int(u.get("completion_tokens") or 0)
    usage["calls"] += 1
    return parse_label(str(data["choices"][0]["message"]["content"] or ""))


async def _fetch(org: str, namespaces: list[str], days: int, ch: Any) -> list[dict[str, Any]]:
    # Every version of every key that received more than one version in the
    # window, across sessions (a supersession is a later session writing the
    # same key). No FINAL — the versions table is the history, not the state.
    return await ch.query_all(
        """
        SELECT namespace, agent, user_id, session_id, memory_key, version, value,
               toString(status) AS status, toString(created_at) AS created_at
        FROM loom.memory_versions
        WHERE org = {org:String} AND namespace IN {nss:Array(String)}
          AND (org, namespace, agent, user_id, memory_key) IN (
              SELECT org, namespace, agent, user_id, memory_key
              FROM loom.memory_versions
              WHERE org = {org:String} AND namespace IN {nss:Array(String)}
                AND created_at > now() - INTERVAL {days:UInt32} DAY
              GROUP BY org, namespace, agent, user_id, memory_key
              HAVING uniq(version) > 1)
          AND redacted_at IS NULL
        """,
        params={"org": org, "nss": list(namespaces), "days": int(days)},
    )


async def connect() -> Any:
    """The server's ClickHouse client, connected once: the one `audit` reads
    through. A run that pays for its writes before the audit calls this first,
    so a ClickHouse that does not answer is found before the spend."""
    from server.core.ch import get_client

    ch = get_client()
    if not ch.connected:
        await ch.connect()
    return ch


async def audit(
    org: str,
    namespaces: list[str],
    *,
    days: int = 7,
    sample: int = 200,
    seed: int = 7,
    judge: str = DEFAULT_JUDGE,
    concurrency: int = 4,
) -> dict[str, Any]:
    """Label the rated version pairs of `namespaces` (`sample` of them; 0 = every
    one), print the summary and return the record `--out` writes."""
    import httpx

    ch = await connect()
    rows = await _fetch(org, namespaces, days, ch)
    pairs = pair_versions(rows)
    # A re-version replaced nothing: it gets no label and no judge call, so the
    # sample, which bounds the judge calls, is drawn from the other pairs alone.
    rated = [p for p in pairs if not p.reversion]
    sampled = rated
    if sample and len(rated) > sample:
        sampled = random.Random(seed).sample(rated, sample)
    identical = sum(1 for p in sampled if _identical(p))
    print(
        f"supersession audit: {org} namespaces={len(namespaces)} days={days} "
        f"version rows={len(rows)} pairs={len(pairs)} "
        f"re-versions={len(pairs) - len(rated)} rated={len(rated)} "
        f"sampled={len(sampled)} byte-identical={identical}"
    )
    api_key = os.environ.get("OPENAI_API_KEY", "")
    usage = {"tin": 0, "tout": 0, "calls": 0}
    if not api_key:
        print("OPENAI_API_KEY unset: labelling only byte-identical pairs as restates")
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient() as client:

        async def one(p: VersionPair) -> None:
            async with sem:
                if _identical(p) or not api_key:
                    p.label = "restates" if _identical(p) else ""
                    return
                try:
                    p.label = await _judge(client, api_key=api_key, model=judge, p=p, usage=usage)
                except Exception as e:  # noqa: BLE001 — one failed judge is an unlabelled pair
                    print(f"  judge failed for {p.memory_key}: {e}", file=sys.stderr)

        await asyncio.gather(*[one(p) for p in sampled])
    s = summarize(pairs)
    false_rate, omission_rate = s.false_supersession_rate, s.omission_rate
    over = f" of {s.pairs} labelled pairs" if s.pairs else ""
    print(
        f"\n# labelled pairs: {s.pairs} of {len(sampled)} sampled  (judge calls "
        f"{usage['calls']}, tokens in/out {usage['tin']}/{usage['tout']})"
    )
    for k in LABELS:
        n = s.labels[k]
        print(f"  {k:<12} {n:>5}  {100 * n / s.pairs if s.pairs else 0:5.1f}%")
    print(f"\n  false-supersession rate (unrelated + restates): {_pct(false_rate)}{over}")
    print(f"  omission rate (narrows):                        {_pct(omission_rate)}{over}")
    print(f"\n# re-versions of one stored row, in neither rate: {s.reversions.total()}")
    for move, n in s.reversions.most_common():
        print(f"  {move:<24} {n:>5}")
    return {
        "org": org,
        "namespaces": list(namespaces),
        "days": days,
        "judge": judge,
        "version_rows": len(rows),
        "pairs": len(pairs),
        "reversions": {"total": s.reversions.total(), "by_move": dict(s.reversions)},
        "rated_pairs": s.rated,
        "sampled": len(sampled),
        "labelled": s.pairs,
        "labels": dict(s.labels),
        "false_supersession_rate": None if false_rate is None else round(false_rate, 4),
        "omission_rate": None if omission_rate is None else round(omission_rate, 4),
        "examples": {
            k: [
                {"key": p.memory_key, "older": p.older_value[:200], "newer": p.newer_value[:200]}
                for p in pairs
                if p.label == k
            ][:5]
            for k in LABELS
        },
    }


async def main_async(args: argparse.Namespace) -> int:
    record = await audit(
        args.org,
        args.namespace,
        days=args.days,
        sample=args.sample,
        seed=args.seed,
        judge=args.judge,
        concurrency=args.concurrency,
    )
    if args.out:
        Path(args.out).write_text(json.dumps(record, indent=1, default=str))
        print(f"wrote {args.out}")
    rate = record["false_supersession_rate"]
    if args.max_false_rate is not None and rate is not None and rate > args.max_false_rate:
        print(f"GATE: false-supersession rate {rate:.3f} > {args.max_false_rate}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--org", required=True)
    p.add_argument(
        "--namespace", action="append", required=True, help="repeat to audit several namespaces"
    )
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--sample", type=int, default=200, help="rated pairs to label; 0 = every one")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--judge", default=DEFAULT_JUDGE)
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--max-false-rate", type=float, default=None)
    p.add_argument("--out", default="")
    return asyncio.run(main_async(p.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
