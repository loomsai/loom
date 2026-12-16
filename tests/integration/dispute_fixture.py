"""The dispute cases of one definition, observed on the four reads that mark it.

A case writes two definitions of "Active user" in a namespace of its own and reads the
promoted one through `memory.search`, `search.query`, `context.pack` and `memory.ask`,
each asked for one hit, so the other claim is printed as an item and never as a hit.
`observation` is what one answer says about the served definition: its mark, the other
claims its dispute object carries, and the text the read printed. The case `alone`
writes the promoted definition only: the control for what a reader is told and for the
stored answer.

`memory.ask` does not return the prompt its reader is given, so `run_cases` runs every
case in an application this module owns: a subprocess that serves the application over
the ASGI transport on the configured ClickHouse, with authentication required, no
background worker, the fake embedder and the fake model, whose `complete` is wrapped to
record each reader prompt. The subprocess prints one document of observations; a case
that raised is in it under `error`.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import re
import subprocess
import sys
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from tests.integration._mirror_ask_asgi import _ROOT, _environment, _stop_owned
from tests.integration._redact import redact

READS = ("memory.search", "search.query", "context.pack", "memory.ask")
SERVED_KEY, OTHER_KEY = "definition/active-user", "definition/active-user-finance"
VAULT_KEY = "definition/active-user-vault"
THIRTY = {"term": "Active user", "body": "Signed in during the last 30 days."}
NINETY = {"term": "active  USER", "body": "Signed in during the last 90 days."}
SIXTY_BODY = "Signed in during the last 60 days."
FORTY_FIVE_BODY = "Signed in during the last 45 days."
# Words no id or hash can spell: a match in an answer is the row's own text.
VAULT_WORDS = "quartz-heron"
QUERY = "how many active user accounts do we have"
# A question of a shape whose reader is told that the later-dated position is the
# current one, unless its window holds definitions of one name.
LATEST_QUERY = "what is the current status of the active user definition"
# The agent every read is asked as.
READER = "bot"
CASES = (
    "alone",
    "same_scope",
    "team_difference",
    "inaccessible",
    "narrowed",
    "repeated",
    "allow_then_edit",
    "confirm_then_edit",
    "later_run",
)

_DOCUMENT = "DISPUTE_FIXTURE_DOCUMENT "
# How long a read is repeated for the state its case waits for; the last answer is
# recorded either way, and the test judges it.
_WAIT_S = 30.0
# The reader prompts of the ask the calling task sent.
_prompts: contextvars.ContextVar[list[tuple[str, str]] | None] = contextvars.ContextVar(
    "dispute_fixture_prompts", default=None
)
# Whether the model answers that ask with a sentence that cites the served definition.
_cited: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "dispute_fixture_cited", default=False
)


def read_body(op: str, query: str = QUERY) -> dict[str, Any]:
    """What a case sends to `op`: the question, for one hit. The ask calls its model
    every time, so every ask has a prompt to record."""
    more = {"llm_cache": False} if op == "memory.ask" else {}
    return {"agent": READER, "query": query, "top_k": 1, **more}


# An ask of the question that is allowed a stored answer, read from the excerpts
# alone: an answer that opened its sources is never stored.
_STORED = {**read_body("memory.ask"), "precedents": True, "depth": "excerpt"}


def _served(op: str, out: dict[str, Any], ns: str) -> tuple[str, dict[str, Any], str]:
    """The definition `out` serves first: its key, its guidance and its own text."""
    if op == "context.pack":
        prefix = f"memory:{ns}/"
        for line in out.get("use_guidance") or []:
            if line["section"] == "memories" and line["citation"].startswith(prefix):
                return line["citation"].removeprefix(prefix), line["use_guidance"], ""
        return "", {}, ""
    results = (out["memory"] if op == "search.query" else out).get("results") or []
    for hit in results[:1]:
        if hit["memory_key"].startswith("definition/"):
            return hit["memory_key"], hit.get("use_guidance") or {}, hit["content_excerpt"]
    return "", {}, ""


def _items(op: str, text: str) -> list[str]:
    """What `text` prints for the other claim: the words after the label of each item
    of its key (in a reader's prompt, the words of its type parenthesis)."""
    key = re.escape(OTHER_KEY)
    if op == "memory.ask":
        return re.findall(rf"\[{key}\] \(definition; ([^)]*)\)", text)
    return re.findall(rf"^\s*- \[[^\]\n]*{key}[^\]\n]*\] (.*)$", text, flags=re.MULTILINE)


def observation(
    op: str, out: dict[str, Any], ns: str, prompts: list[tuple[str, str]] | None = None
) -> dict[str, Any]:
    """What the answer `out` of `op` says about the definition it serves. `prompts` are
    the system and user prompts an ask's reader was given."""
    key, guidance, excerpt = _served(op, out, ns)
    detail = guidance.get("definition_dispute") or {}
    system = "\n".join(s for s, _ in prompts or [])
    if op == "memory.ask":
        text = "\n".join(u for _, u in prompts or [])
    elif op == "context.pack":
        text = out["rendered"]
    else:
        text = (out["memory"] if op == "search.query" else out).get("reader_block") or ""
    return {
        "status": 200,
        "served": key,
        "excerpt": excerpt,
        "dispute": guidance.get("dispute"),
        "object": bool(detail),
        "state": detail.get("state"),
        "names": detail.get("names"),
        "applies_to": detail.get("applies_to"),
        "others": [
            {
                name: other[name]
                for name in (
                    "memory_key",
                    "version",
                    "content_sha256",
                    "applies_to",
                    "body",
                    "actor",
                )
            }
            for other in detail.get("others") or []
        ],
        "text": text,
        "items": _items(op, text),
        "system": system,
        "source": out.get("source", ""),
        # Whether the answer says its dispute mark could not be read.
        "unread": "dispute_mark_unread" in json.dumps(out, default=str),
        "answer": json.dumps(out, sort_keys=True, default=str),
    }


def mark(seen: dict[str, Any]) -> dict[str, Any]:
    """The part of an observation every read of one revision must agree on."""
    return {
        name: seen.get(name)
        for name in ("served", "dispute", "object", "state", "names", "applies_to", "others")
    }


def run_cases(orgs: dict[str, str]) -> dict[str, Any]:
    """Run every case in the owned application, the case named `name` in the org
    `orgs[name]`, and return the document of what each observed."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "tests.integration.dispute_fixture"],
        cwd=_ROOT,
        env=_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        output, _ = proc.communicate(json.dumps({"orgs": orgs}), timeout=900)
        documents = [line for line in output.splitlines() if line.startswith(_DOCUMENT)]
        assert proc.returncode == 0 and documents, redact(output[-8000:])
        return dict(json.loads(documents[-1].removeprefix(_DOCUMENT)))
    finally:
        try:
            _stop_owned(proc)
        finally:
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    pipe.close()


# ---- inside the owned application


class _Space:
    """One case's namespace in the owned application, and its callers: an administrator
    who promotes and decides, a writer of the other claim, a reader, and a reader whose
    token is narrowed to one user."""

    def __init__(self, client: Any, org: str) -> None:
        from server.auth.jwt import mint_token

        self.client, self.org = client, org
        self.ns = f"case-{uuid.uuid4().hex[:8]}"

        def token(subject: str, role: str, **more: Any) -> str:
            return mint_token(subject, org, [self.ns], [role], ttl_seconds=3600, **more)

        self.admin = token("lead", "admin")
        self.writer = token("analyst", "writer")
        self.reader = token("reader", "viewer")
        self.narrowed = token("one-user", "viewer", read_user_id="u1")

    async def post(self, op: str, token: str, body: dict[str, Any]) -> Any:
        from tests.integration._resources import past_rate_limit

        sent = {"org": self.org, "namespace": self.ns, **body}
        headers = {"Authorization": f"Bearer {token}"}
        return await past_rate_limit(
            lambda: self.client.post(f"/v1/{op}", json=sent, headers=headers)
        )

    async def call(self, op: str, token: str, **body: Any) -> dict[str, Any]:
        response = await self.post(op, token, body)
        assert response.status_code == 200, (op, response.status_code, response.text[:600])
        return dict(response.json())

    async def define(self, key: str, value: dict[str, Any], **more: Any) -> dict[str, Any]:
        """A definition saved for the whole namespace: the row `memory.get` serves. The
        served key is the administrator's write and every other key the writer's."""
        token = self.admin if key == SERVED_KEY else self.writer
        row = {"agent": "-", "memory_key": key}
        await self.call("memory.set", token, **row, value=value, memory_type="definition", **more)
        return await self.call("memory.get", self.admin, **row)

    async def serve(self, value: dict[str, Any]) -> dict[str, Any]:
        """Write the served definition and promote that text."""
        row = await self.define(SERVED_KEY, value)
        promote = {"memory_key": SERVED_KEY, "approved_sha256": row["content_sha256"]}
        await self.call("memory.promote", self.admin, agent="-", **promote)
        return row

    async def pair(
        self, served: dict[str, Any] = THIRTY, other: dict[str, Any] = NINETY
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return await self.serve(served), await self.define(OTHER_KEY, other)

    async def decide(self, decision: str, served: dict[str, Any], other: dict[str, Any]) -> None:
        """`conflicts.resolve` on the two definitions as `memory.get` served them."""
        out = await self.call(
            "conflicts.resolve",
            self.admin,
            memory_id=served["memory_id"],
            peer_id=other["memory_id"],
            decision=decision,
            reason="two teams count different windows",
            approved_sha256=served["content_sha256"],
            peer_approved_sha256=other["content_sha256"],
        )
        assert out["resolved"] is True, out

    async def read(
        self, op: str, token: str, body: dict[str, Any] | None = None, *, cited: bool = False
    ) -> dict[str, Any]:
        """One read and what it observed. With `cited`, the model's answer to an ask
        cites the served definition by its key, as an answer that is stored does."""
        prompts: list[tuple[str, str]] = []
        _prompts.set(prompts)
        _cited.set(cited)
        try:
            response = await self.post(op, token, body or read_body(op))
        finally:
            _prompts.set(None)
            _cited.set(False)
        if response.status_code != 200:
            return {"status": response.status_code, "answer": response.text[:2000]}
        return observation(op, response.json(), self.ns, prompts)

    async def reads(
        self, wanted: Callable[[dict[str, Any]], bool], token: str = ""
    ) -> dict[str, dict[str, Any]]:
        """Each of the four reads, repeated until `wanted` holds for what it observed
        or the wait is spent: the last observation of each."""
        seen: dict[str, dict[str, Any]] = {}
        for op in READS:
            seen[op] = await _until(lambda op=op: self.read(op, token or self.reader), wanted)
        return seen


async def _until(
    read: Callable[[], Awaitable[dict[str, Any]]], wanted: Callable[[dict[str, Any]], bool]
) -> dict[str, Any]:
    deadline = time.monotonic() + _WAIT_S
    while True:
        seen = await read()
        if wanted(seen) or time.monotonic() > deadline:
            return seen
        await asyncio.sleep(0.2)


def _reads(state: str | None, other: dict[str, Any] | None = None) -> Callable[..., bool]:
    """Whether an observation carries a dispute object of `state` whose other claim is
    the revision `other`; with no state, whether it reads `none` with no object."""

    def wanted(seen: dict[str, Any]) -> bool:
        if state is None:
            return seen.get("dispute") == "none" and not seen.get("object")
        versions = [o["version"] for o in seen.get("others") or []]
        return seen.get("state") == state and (other is None or versions == [other["version"]])

    return wanted


async def _latest(space: _Space, wanted: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """The ask of the latest-word question, repeated until `wanted` holds."""
    body = read_body("memory.ask", LATEST_QUERY)
    return await _until(lambda: space.read("memory.ask", space.reader, body), wanted)


async def _alone(space: _Space) -> dict[str, Any]:
    """One definition and no other claim: what the notes and the stored answer of a
    disputed name are judged against."""
    served = await space.serve(THIRTY)
    seen = {"served": served, "reads": await space.reads(_reads(None))}
    seen["latest"] = await _latest(space, _reads(None))
    # The question, allowed a stored answer and given a model answer that cites its
    # hit, until an ask is served the answer an earlier one stored.
    stored = await _until(
        lambda: space.read("memory.ask", space.reader, _STORED, cited=True),
        lambda ask: ask.get("source") == "precedent",
    )
    seen["stored"] = stored.get("source")
    return seen


async def _same_scope(space: _Space) -> dict[str, Any]:
    from server.memory.app import after_write

    served, other = await space.pair()
    seen = {"served": served, "other": other, "reads": await space.reads(_reads("suspected"))}
    seen["latest"] = await _latest(space, _reads("suspected", other))
    # The question twice, as `_alone` asks it. What the first ask would store is
    # written before the second is sent.
    first = await space.read("memory.ask", space.reader, _STORED, cited=True)
    await after_write.drain(_WAIT_S)
    second = await space.read("memory.ask", space.reader, _STORED, cited=True)
    seen["asked_twice"] = [first.get("source"), second.get("source")]
    return seen


async def _team_difference(space: _Space) -> dict[str, Any]:
    served, other = await space.pair(
        {**THIRTY, "applies_to": {"team": "Growth"}}, {**NINETY, "applies_to": {"team": "Finance"}}
    )
    return {"served": served, "other": other, "reads": await space.reads(_reads("alternatives"))}


async def _inaccessible(space: _Space) -> dict[str, Any]:
    served = await space.serve(THIRTY)
    vault = {"term": "Active user", "body": f"The door code is {VAULT_WORDS}."}
    high = await space.define(VAULT_KEY, vault, sensitivity="high")

    async def compared() -> dict[str, Any]:
        return await space.call("memory.definitions.disputes", space.admin)

    # The row labelled high is among the namespace's definitions before any read.
    listed = await _until(compared, lambda out: (out["compared"], out["skipped"]) == (1, 1))
    return {
        "served": served,
        "high": {name: high.get(name) for name in ("memory_id", "version", "content_sha256")},
        "skipped": listed["skipped"],
        "reads": await space.reads(_reads(None)),
    }


async def _narrowed(space: _Space) -> dict[str, Any]:
    served, other = await space.pair()
    whole = await space.reads(_reads("suspected", other))
    narrowed = await space.reads(
        lambda seen: bool(seen.get("served")) and seen.get("dispute") == "unknown", space.narrowed
    )
    return {"served": served, "other": other, "reads": whole, "narrowed": narrowed}


async def _repeated(space: _Space) -> dict[str, Any]:
    served, other = await space.pair()
    seen: dict[str, Any] = {"first": await space.reads(_reads("suspected", other))}
    served, other = await space.pair()
    seen["again"] = await space.reads(_reads("suspected", other))
    listed = await space.call("memory.definitions.disputes", space.admin)
    seen["disputes"] = len(listed["disputes"])
    await space.decide("allow", served, other)
    seen["allowed"] = await space.reads(_reads("allowed", other))
    served, other = await space.pair()
    seen["allowed_again"] = await space.reads(_reads("allowed", other))
    return seen


async def _decide_then_edit(space: _Space, decision: str, state: str) -> dict[str, Any]:
    served, other = await space.pair()
    seen: dict[str, Any] = {"other": other}
    seen["before"] = await space.reads(_reads("suspected", other))
    await space.decide(decision, served, other)
    seen["decided"] = await space.reads(_reads(state, other))
    seen["edited_other"] = await space.define(OTHER_KEY, {**NINETY, "body": SIXTY_BODY})
    seen["edited"] = await space.reads(_reads("suspected", seen["edited_other"]))
    return seen


async def _allow_then_edit(space: _Space) -> dict[str, Any]:
    return await _decide_then_edit(space, "allow", "allowed")


async def _confirm_then_edit(space: _Space) -> dict[str, Any]:
    return await _decide_then_edit(space, "confirm", "confirmed")


async def _later_run(space: _Space) -> dict[str, Any]:
    served, other = await space.pair()
    seen: dict[str, Any] = {"first": await space.reads(_reads("suspected", other))}
    # The other claim comes to say what the served one says.
    await space.define(OTHER_KEY, {**NINETY, "body": THIRTY["body"]})
    seen["agreed"] = await space.reads(_reads(None))
    # The served definition is rewritten and promoted again: the other claim, which
    # still says thirty days, disagrees with it.
    served = await space.serve({**THIRTY, "body": FORTY_FIVE_BODY})
    other = await space.call("memory.get", space.admin, agent="-", memory_key=OTHER_KEY)
    seen["rewritten"] = await space.reads(
        lambda s: (
            _reads("suspected", other)(s)
            and FORTY_FIVE_BODY in s.get("excerpt", "") + s.get("text", "")
        )
    )
    await space.decide("allow", served, other)
    seen["allowed"] = await space.reads(_reads("allowed", other))
    seen["other"] = other
    return seen


_RUNS: dict[str, Callable[[_Space], Awaitable[dict[str, Any]]]] = {
    "alone": _alone,
    "same_scope": _same_scope,
    "team_difference": _team_difference,
    "inaccessible": _inaccessible,
    "narrowed": _narrowed,
    "repeated": _repeated,
    "allow_then_edit": _allow_then_edit,
    "confirm_then_edit": _confirm_then_edit,
    "later_run": _later_run,
}


def _recording(original: Any) -> Any:
    """The fake model's `complete`, noting each prompt a reader of the calling task's
    ask is given."""

    async def complete(client: Any, system: str, user: str, **kwargs: Any) -> Any:
        from server.observability.genai import current_stage

        result = await original(client, system, user, **kwargs)
        prompts = _prompts.get()
        if prompts is None or not str(current_stage()).startswith("ask_synthesize"):
            return result
        prompts.append((system, user))
        if not _cited.get():
            return result
        text = f"The definition answers it [{SERVED_KEY}]."
        return replace(result, text=text, tokens_out=len(text) // 4)

    return complete


async def _case(client: Any, name: str, org: str) -> dict[str, Any]:
    try:
        return await _RUNS[name](_Space(client, org))
    except Exception:  # noqa: BLE001 — one case that raised must not hide the others
        return {"error": traceback.format_exc()[-4000:]}


async def _main(payload: dict[str, Any]) -> None:
    from unittest.mock import patch

    import httpx

    from server.core.ch import set_query_tag
    from server.llm.fake import FakeLLMClient
    from server.main import app
    from server.settings import settings

    assert settings.auth_actually_required()
    assert settings.background_workers == "off"
    async with app.router.lifespan_context(app):
        set_query_tag("test.dispute_fixture")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=60) as c:
            health = (await c.get("/v1/health")).json()
            assert health["ch_ok"] is True
            assert health["fake_embedding"] is health["fake_llm"] is True
            recording = _recording(FakeLLMClient.complete)
            with patch.object(FakeLLMClient, "complete", recording):
                # One case at a time: a mark has a fifth of a second to be read, which
                # the cases at once in one process do not leave it.
                seen = {name: await _case(c, name, org) for name, org in payload["orgs"].items()}
    print(_DOCUMENT + json.dumps(seen, default=str), flush=True)


if __name__ == "__main__":
    asyncio.run(_main(json.load(sys.stdin)))
