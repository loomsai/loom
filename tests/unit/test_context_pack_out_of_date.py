"""context.pack labels a memory a merged or closed PR or issue made out of date, in the
startup listing, the `memory_stack` section and a taken-up namespace's pins, with the
legend line that explains the label. A session start whose hook prints the attention
section (`attention_slot`, in a checkout) carries the caller's own out-of-date memories
of that repository in `out_of_date`, which leave the pack's own sections, or the coverage
gap when nothing is listed and a line is worth it."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import authz
from server.auth.jwt import AuthInfo
from server.code.app import memory_links
from server.code.domain.index import repos
from server.code.domain.index.remote import repo_tag
from server.code.domain.index.repos import RepoConfig
from server.core.errors import IdentityIncompleteError
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    read_filters_bound,
    resolve_read_filters,
    row_in_read_scope,
)
from server.memory.api.models_lifecycle import MemoryStackOutput, _StackEntry
from server.memory.app import event_ref_reads
from server.memory.app.code_link_reads import memory_inputs
from server.memory.domain import record_kinds, served_label
from server.memory.domain.decision_schema import PROPOSED_TAG
from server.memory.domain.event_refs import EventFlag
from server.memory.domain.request_repo import set_request_client, set_request_repo
from server.memory.store import code_links as link_store
from server.memory.store import event_refs as event_refs_store
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from server.transport import mcp_call
from server.transport.lean_results import lean_pack
from tests.unit import checked_pack_fakes
from tests.unit.checked_pack_fakes import install_pack_target
from tests.unit.event_ref_fakes import (
    MERGED_AT,
    WIDGETS,
    WIDGETS_TAG,
    marked_head,
    pr_12_merged,
    repo_entry,
)
from tests.unit.principals import acting_as, principal
from tests.unit.single_user import serve
from tests.unit.test_context_pack_other_namespaces import HOME, _hit, _row, _stored, _World

OUT_OF_DATE = "(out of date: PR #12 merged 2026-12-09)"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "gateway")
    return _World(monkeypatch)


def _memory(namespace: str, key: str, text: str, **fields: Any) -> Any:
    """A stored row as the full `list_by_namespace` read answers it, tagged with the
    widgets repository."""
    value = json.dumps(text)
    return _stored(
        _row(
            namespace,
            key,
            text,
            **{
                "memory_id": f"id-{key}",
                "content_sha256": hashlib.sha256(value.encode()).hexdigest(),
                "tags": [WIDGETS_TAG],
                "files": [],
                "verified_by": "",
                "verified_sha256": "",
                "verified_at": None,
                **fields,
            },
        )
    )


def _flag(writer: str = "") -> EventFlag:
    return EventFlag(
        ref="#12", kind="pr", state="merged", at=MERGED_AT, cue="in_progress", writer=writer
    )


def test_startup_listing_labels_marked_rows(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A startup pack with no query lists a memory naming a file whose PR merged with its
    label and the legend; the other row keeps its bytes."""
    marked = _memory(HOME, "auth", "Auth refactor waits on PR #12.", files=["src/a.py"])
    plain = _memory(HOME, "deploys", "Deploys are Tue/Thu.", day=2)
    world.rows[HOME] = [marked, plain]
    pr_12_merged(monkeypatch, [vars(marked)])
    out = world.pack()
    assert out.sections["memories"].splitlines() == [
        f"{served_label.OUT_OF_DATE_PART}{served_label.OTHERS_CLAUSE}.",
        "- [memory:home/deploys by=human:lee date=2026-01-02] Deploys are Tue/Thu.",
        f"- [memory:home/auth by=human:lee date=2026-01-01] {OUT_OF_DATE}"
        " Auth refactor waits on PR #12.",
    ]


def _stack(monkeypatch: pytest.MonkeyPatch, *entries: _StackEntry) -> None:
    async def handler(_input: Any) -> MemoryStackOutput:
        return MemoryStackOutput(
            entries=list(entries),
            tokens_used=sum(e.tokens for e in entries),
            tokens_budget=900,
            truncated=False,
            section_counts={"pinned": len(entries)},
        )

    install_pack_target(monkeypatch, "server.memory.app.stack.handle_memory_stack", handler)


def _pin(key: str, text: str, *, actor: str, event: EventFlag | None) -> _StackEntry:
    return _StackEntry(
        section="pinned",
        memory_key=key,
        memory_type="semantic",
        value=text,
        tokens=len(text) // 4,
        pinned=True,
        actor=actor,
        event=event,
    )


def test_stack_and_taken_up_pins_carry_the_label(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marked pin prints its label in the `memory_stack` section and in a taken-up
    namespace's pins, each section with the legend. The stack's legend names the
    teammate clause only beside a teammate's labelled entry (its flag names a writer):
    every stack line prints `by=`, the caller's own too."""
    own = _pin("auth", "Auth refactor waits on PR #12.", actor="human:me", event=_flag())
    plain = _pin("deploys", "Deploys are Tue/Thu.", actor="human:me", event=None)
    _stack(monkeypatch, own, plain)
    assert world.pack().sections["memory_stack"].splitlines() == [
        f"{served_label.OUT_OF_DATE_PART}.",
        f"- [pinned/auth by=human:me] {OUT_OF_DATE} Auth refactor waits on PR #12.",
        "- [pinned/deploys by=human:me] Deploys are Tue/Thu.",
    ]

    theirs = _pin("login", "Login waits on PR #12.", actor="human:ana", event=_flag("human:ana"))
    _stack(monkeypatch, own, theirs)
    section = world.pack().sections["memory_stack"].splitlines()
    assert section[0] == f"{served_label.OUT_OF_DATE_PART}{served_label.OTHERS_CLAUSE}."
    assert section[2] == f"- [pinned/login by=human:ana] {OUT_OF_DATE} Login waits on PR #12."

    _stack(monkeypatch, plain)
    team_pin = _memory("team", "rules/auth", "Auth refactor waits on PR #12.")
    world.take_up("team", rows=[team_pin, _memory("team", "rules/lint", "Run make lint.", day=2)])
    pr_12_merged(monkeypatch, [vars(team_pin)])
    out = world.pack()
    assert out.sections["memory_stack"] == "- [pinned/deploys by=human:me] Deploys are Tue/Thu."
    assert out.sections["other_namespaces"].splitlines() == [
        f"{served_label.OUT_OF_DATE_PART}{served_label.OTHERS_CLAUSE}.",
        "- [memory:team/rules/lint by=human:lee date=2026-01-02] Run make lint.",
        f"- [memory:team/rules/auth by=human:lee date=2026-01-01] {OUT_OF_DATE}"
        " Auth refactor waits on PR #12.",
    ]


# --- slot 1: the caller's own out-of-date memories at session start ---------------------

TRUNK = "code-widgets"
ME = "human:me@example.com"
WRITTEN = datetime(2026, 12, 1, 9, 0)
SECRET = "https://git.example.internal/acme/secret.git"
SECRET_TAG = repo_tag(SECRET)
NOWHERE_TAG = repo_tag("https://github.com/acme/elsewhere.git")


def _caller(*roles: Role, **fields: Any) -> AuthInfo:
    """The developer whose session starts: a person, with sign-in."""
    return principal(
        *roles,
        org="o",
        namespaces=(HOME, TRUNK),
        subject="me@example.com",
        service_account=False,
        **fields,
    )


def _december(day: int) -> datetime:
    return datetime(2026, 12, day, 9, 0)


def _own(key: str, text: str, *, day: int = 1, **fields: Any) -> Any:
    """A listed memory the caller wrote, not pinned, tagged with the widgets repository."""
    return _memory(HOME, key, text, day=day, **{"pinned": False, "actor": ME, **fields})


class _Marks:
    """The widgets repository indexed into `TRUNK` with every check on, and the memories
    `mark` makes out of date, as every read sees them: the ref store's cued refs (the
    listing's labels and the slot), their heads, the mirror's PRs and the caller's
    grants. The namespace's refs, the cued-ref check and the heads are kept to the read
    scope they are handed, as their statements keep them. The slot's ref reads, its heads
    reads and its cued-ref checks (S8) are recorded with the scope each was handed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.refs: list[dict[str, Any]] = []
        self.heads: list[dict[str, Any]] = []
        self.prs: dict[int, list[dict[str, Any]]] = {}
        self.reach: dict[str, bool | None] = {}
        self.own_namespace = False
        self.cued = False  # what S8 answers over the whole namespace
        self.cued_reads: list[list[str]] = []
        self.cued_scopes: list[ReadFilters] = []
        self.ref_scopes: list[ReadFilters] = []
        self.head_scopes: list[ReadFilters] = []
        self.slot_reads = 0
        for name in (
            "code_self_service_enabled",
            "code_pr_history_enabled",
            "code_gh_items_enabled",
            "memory_code_links_enabled",
        ):
            monkeypatch.setattr(settings, name, True)
        for name in (
            "_registry_repos",
            "_registry_namespaces",
            "_page_namespaces",
            "_registry_loaded",
        ):
            monkeypatch.setattr(repos, name, getattr(repos, name))  # restored after the test
        self.index(repo_entry(WIDGETS, TRUNK, "acme/widgets"))
        monkeypatch.setattr(event_refs_store, "cued_for_memories", self._for_memories)
        monkeypatch.setattr(event_refs_store, "cued_in_namespace", self._in_namespace)
        monkeypatch.setattr(event_refs_store, "has_cued_refs", self._has_cued)
        monkeypatch.setattr(link_store, "heads_by_identity", self._heads)
        monkeypatch.setattr(memory_links, "item_states", self._items)
        monkeypatch.setattr(authz, "row_reach", self._row_reach)
        monkeypatch.setattr("server.identity.app.namespace.namespace_is_own", self._is_own)

    def index(self, *entries: RepoConfig) -> None:
        """The org's indexed repositories are `entries` (none: the org indexes none)."""
        repos.set_registry_repos(list(entries), frozenset())

    def mark(self, row: Any, pr: int, day: int, *, cns: str = TRUNK, **head: Any) -> Any:
        """`row` names PR `pr` of `cns` in in-progress wording, its text written on 1
        December, and the PR merged on `day` of December. `head` changes the head the
        slot reads. Returns `row`."""
        record = marked_head(
            json.loads(row.value),
            namespace=row.namespace,
            agent=row.agent,
            user_id=row.user_id,
            session_id=row.session_id,
            memory_key=row.memory_key,
            actor=row.actor,
            mid=row.memory_id,
            tags=list(row.tags),
            files=list(row.files),
            sha=row.content_sha256,
            pinned=row.pinned,
            sensitivity=row.sensitivity,
        )
        record.update(head)
        self.heads.append(record)
        self.refs.append(
            event_refs_store.ref_row(
                org="o",
                namespace=row.namespace,
                memory_id=row.memory_id,
                agent=row.agent,
                user_id=row.user_id,
                session_id=row.session_id,
                memory_key=row.memory_key,
                code_namespace=cns,
                ref=str(pr),
                cue="in_progress",
                cue_version=3,
                inputs_hash=memory_inputs(record, cns),
                written_at=WRITTEN,
            )
        )
        self.prs[pr] = [
            {
                "src": "gh",
                "is_pr": True,
                "state": "closed",
                "state_reason": "",
                "title": "Auth refactor",
                "opened_at": WRITTEN - timedelta(days=10),
                "closed_at": _december(day),
                "merged_at": _december(day),
            }
        ]
        return row

    async def _for_memories(self, org: str, keys: list[tuple[str, str]]) -> list[dict[str, Any]]:
        return [dict(r) for r in self.refs if (r["namespace"], r["memory_id"]) in keys]

    async def _in_namespace(
        self, org: str, ns: str, *, scope: ReadFilters, **kw: Any
    ) -> list[dict[str, Any]]:
        self.slot_reads += 1
        self.ref_scopes.append(scope)
        rows = [r for r in self.refs if r["namespace"] == ns and _inside(scope, r)]
        if kw.get("cns"):
            rows = [r for r in rows if r["code_namespace"] == kw["cns"]]
        return [dict(r) for r in rows][: kw["limit"]]

    async def _has_cued(
        self, org: str, ns: str, code_namespaces: list[str], *, scope: ReadFilters
    ) -> bool:
        self.cued_reads.append(list(code_namespaces))
        self.cued_scopes.append(scope)
        if not scope.narrowed:
            return self.cued
        return any(
            r["namespace"] == ns and r["code_namespace"] in code_namespaces and _inside(scope, r)
            for r in self.refs
        )

    async def _heads(
        self, org: str, memories: list[tuple], *, scope: ReadFilters
    ) -> list[dict[str, Any]]:
        self.head_scopes.append(scope)
        mids = {m[5] for m in memories}
        return [h for h in self.heads if h["mid"] in mids and _inside(scope, h)]

    async def _items(self, org: str, ns: str, numbers: list[int]) -> dict[int, list[dict]]:
        return {n: self.prs[n] for n in numbers if n in self.prs}

    async def _row_reach(self, org: str, namespace: str, role: Any = None) -> bool | None:
        return self.reach.get(namespace, True)

    async def _is_own(self, org: str, namespace: str, auth: Any = None) -> bool:
        return self.own_namespace or not settings.auth_actually_required()


def _inside(scope: ReadFilters, row: dict[str, Any]) -> bool:
    """Whether a ref or a head lies inside `scope`, as the statements' predicate keeps it."""
    return row_in_read_scope(scope, row["user_id"], row["session_id"])


@pytest.fixture
def marks(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Marks:
    return _Marks(monkeypatch)


def _in_checkout(work: Any, *, client: str = "claude-code", repo: str = WIDGETS_TAG) -> Any:
    """`work()` as a request from the widgets checkout (X-Loom-Repo, X-Loom-Client), in
    a context of its own."""

    def run() -> Any:
        set_request_repo(repo)
        set_request_client(client)
        return work()

    return contextvars.copy_context().run(run)


def _start(
    world: _World,
    *,
    client: str = "claude-code",
    repo: str = WIDGETS_TAG,
    auth: AuthInfo | None = None,
    signed_in: bool = True,
    **fields: Any,
) -> Any:
    """A session-start pack as the plugin's hook asks for it: `attention_slot` set, from
    the widgets checkout, by the caller (no one with `signed_in` false)."""

    def work() -> Any:
        with acting_as(auth or (_caller() if signed_in else None)):
            return world.pack(**{"attention_slot": True, **fields})

    return _in_checkout(work, client=client, repo=repo)


@dataclass
class _Slot:
    slot: Any
    degraded: list[str]


def _slot(*, client: str = "", repo: str = WIDGETS_TAG, signed_in: bool = True) -> _Slot:
    """`out_of_date_slot` for HOME as a startup pack from the checkout of `repo` runs it,
    and what the read noted."""

    async def read() -> _Slot:
        degradations.begin()
        with acting_as(_caller() if signed_in else None):
            slot = await event_ref_reads.out_of_date_slot("o", HOME, repo_tag=repo)
        return _Slot(slot, degradations.current())

    return _in_checkout(lambda: asyncio.run(read()), client=client, repo=repo)


def _keys(section: str) -> list[str]:
    """The memory keys a section's lines print, in order."""
    return [
        line.split("/", 1)[1].split(" ", 1)[0]
        for line in section.splitlines()
        if line.startswith("- [memory:")
    ]


def _out_of_date(n: int) -> str:
    return f"(out of date: PR #{n} merged 2026-12-{n + 4:02d})"


def test_unprinted_marks_stay_in_listing(world: _World, marks: _Marks) -> None:
    """Four own out-of-date memories: slot 1 prints the two newest events, which leave
    the listing; the other two stay there with their label, and the listing still shows
    `top_k` rows."""
    marked = [
        marks.mark(_own(f"m{n}", f"Auth step {n} in progress in PR #{n}.", day=n), n, n + 4)
        for n in range(1, 5)
    ]
    plain = [_own(f"p{n}", f"Deploy rule {n}.", day=10 + n) for n in range(1, 3)]
    world.rows[HOME] = [*marked, *plain]

    out = _start(world, top_k=4)

    slot = out.out_of_date
    assert [(i.memory_key, i.memory_id, i.event.ref) for i in slot.items] == [
        ("m4", "id-m4", "#4"),
        ("m3", "id-m3", "#3"),
    ]
    assert slot.items[0].line == (
        'Out of date: m4 "Auth step 4 in progress in PR #4." — PR #4 merged 2026-12-08.'
    )
    assert slot.total == 4 and slot.gap is None and slot.coverage.state == "on"
    assert slot.instruction.startswith("Before relying on these,")
    listing = out.sections["memories"]
    assert _keys(listing) == ["p2", "p1", "m2", "m1"]
    assert _out_of_date(2) in listing and _out_of_date(1) in listing
    assert "m4" not in listing and "m3" not in listing


def test_codex_slot_lists_one_item(world: _World, marks: _Marks) -> None:
    """Under Codex slot 1 prints one memory and `total` counts the rest, which stay in
    the listing with their label; without the client header it prints two."""
    world.rows[HOME] = [
        marks.mark(_own(f"m{n}", f"Auth step {n} in progress in PR #{n}.", day=n), n, n + 4)
        for n in range(1, 4)
    ]

    codex = _start(world, client="codex")
    assert [i.memory_key for i in codex.out_of_date.items] == ["m3"]
    assert codex.out_of_date.total == 3
    assert codex.out_of_date.instruction.startswith("Before relying on it,")
    assert _keys(codex.sections["memories"]) == ["m2", "m1"]
    assert _out_of_date(2) in codex.sections["memories"]

    other = _start(world, client="")
    assert [i.memory_key for i in other.out_of_date.items] == ["m3", "m2"]
    assert _keys(other.sections["memories"]) == ["m1"]


@pytest.mark.parametrize("own_namespace", [False, True])
def test_slot_lists_only_own_marks_of_the_checkouts_repository(
    world: _World, marks: _Marks, own_namespace: bool
) -> None:
    """With sign-in slot 1 lists the caller's memories, and in a namespace that is the
    caller's own a teammate's too; never one tagged with another repository, a sensitive
    one, or one that records no writer."""
    marks.own_namespace = own_namespace
    marks.mark(_own("mine", "Auth in progress in PR #1."), 1, 5)
    marks.mark(_own("theirs", "Login in progress in PR #2.", actor="human:ana"), 2, 6)
    marks.mark(_own("nobody", "Billing in progress in PR #3.", actor=""), 3, 7)
    marks.mark(_own("secret", "Keys in progress in PR #4.", sensitivity="high"), 4, 8)
    marks.mark(_own("gears", "Gears in progress in PR #5.", tags=[NOWHERE_TAG]), 5, 9)

    slot = _slot().slot

    expected = ["theirs", "mine"] if own_namespace else ["mine"]
    assert [i.memory_key for i in slot.items] == expected
    assert slot.total == len(expected)
    assert "process:you" not in slot.instruction


def test_own_marks_found_behind_200_teammate_marks(world: _World, marks: _Marks) -> None:
    """Teammates' newer marks never take the places of the caller's own: the filter runs
    before the slot's limit."""
    for n in range(1, 201):
        marks.mark(
            _own(f"t{n}", f"Team step {n} in progress in PR #{n}.", actor="human:ana"), n, 20
        )
    marks.mark(_own("mine-a", "Auth in progress in PR #301."), 301, 10)
    marks.mark(_own("mine-b", "Login in progress in PR #302."), 302, 9)

    slot = _slot().slot

    assert [i.memory_key for i in slot.items] == ["mine-a", "mine-b"]
    assert slot.total == 2


def test_slot_skips_undecided_rows(world: _World, marks: _Marks) -> None:
    """The primer never prints an undecided memory: a floated idea is in neither `items`
    nor `total`; the same idea pinned is decided and listed."""
    marks.mark(
        _own("idea", "Maybe drop the cache in PR #1.", tags=[WIDGETS_TAG, PROPOSED_TAG]), 1, 5
    )
    assert _slot().slot.total == 0

    marks.heads[0]["pinned"] = True
    slot = _slot().slot
    assert [i.memory_key for i in slot.items] == ["idea"] and slot.total == 1


def test_slot_skips_refuted_and_set_aside_rows(world: _World, marks: _Marks) -> None:
    """The primer prints no refuted or set-aside row: a refuted hypothesis and a set-aside
    decision of the caller's own are in neither `items` nor `total`; an open hypothesis
    is listed."""
    for key, kind, state, pr in (
        ("hyp:cache", "hypothesis", [f"{record_kinds.STATUS}refuted"], 1),
        ("jwt", "decision", [f"{record_kinds.SET_ASIDE}priority"], 2),
        ("hyp:pool", "hypothesis", [], 3),
    ):
        row = _own(
            key, f"{key} holds until PR #{pr}.", memory_type=kind, tags=[WIDGETS_TAG, *state]
        )
        marks.mark(row, pr, pr + 4, memory_type=kind)

    slot = _slot().slot

    assert [i.memory_key for i in slot.items] == ["hyp:pool"] and slot.total == 1


def test_query_startup_pack_prints_listed_memory_once(world: _World, marks: _Marks) -> None:
    """A startup pack with a query whose search finds slot 1's memories prints them in
    neither the memories nor the decisions section."""
    marks.mark(_own("auth", "Auth refactor in progress in PR #1."), 1, 5)
    marks.mark(_own("choice", "We keep JWTs until PR #2 lands.", memory_type="decision"), 2, 6)
    world.search_answers(
        home=[
            _hit(HOME, "auth", "Auth refactor in progress in PR #1."),
            _hit(HOME, "choice", "We keep JWTs until PR #2 lands.", memory_type="decision"),
            _hit(HOME, "deploys", "Deploys are Tue/Thu."),
        ]
    )

    out = _start(world, query="auth refactor")

    assert [i.memory_key for i in out.out_of_date.items] == ["choice", "auth"]
    assert "auth" not in out.sections["memories"] and "deploys" in out.sections["memories"]
    assert "decisions" not in out.sections


def test_header_without_opt_in_drops_nothing(world: _World, marks: _Marks) -> None:
    """A startup pack with the checkout's headers but no `attention_slot` (a plugin that
    prints no slot) starts no slot read and keeps every marked memory, with its label,
    in the listing, the query's hits and the `memory_stack` section."""
    rows = [
        marks.mark(_own(f"m{n}", f"Auth step {n} in progress in PR #{n}.", day=n), n, n + 4)
        for n in range(1, 3)
    ]
    world.rows[HOME] = rows
    _stack(
        world.monkeypatch,
        *[_pin(r.memory_key, json.loads(r.value), actor=ME, event=_flag()) for r in rows],
    )

    listed = _start(world, attention_slot=False)
    assert listed.out_of_date is None and marks.slot_reads == 0
    assert _keys(listed.sections["memories"]) == ["m2", "m1"]
    assert _out_of_date(2) in listed.sections["memories"]
    assert "pinned/m1" in listed.sections["memory_stack"]
    assert "pinned/m2" in listed.sections["memory_stack"]

    world.search_answers(home=[_hit(HOME, r.memory_key, json.loads(r.value)) for r in rows])
    found = _start(world, attention_slot=False, query="auth")
    assert found.out_of_date is None and marks.slot_reads == 0
    assert "memory:home/m1" in found.sections["memories"]
    assert "memory:home/m2" in found.sections["memories"]


def test_mcp_startup_pack_keeps_marked_memories(world: _World, marks: _Marks) -> None:
    """The MCP transport turns `attention_slot` off, whatever the call sends: its lean
    result carries no slot, so the pack keeps both marked memories with their label."""
    world.rows[HOME] = [
        marks.mark(_own(f"m{n}", f"Auth step {n} in progress in PR #{n}.", day=n), n, n + 4)
        for n in range(1, 3)
    ]
    arguments: dict[str, Any] = {"mode": "startup", "attention_slot": True}
    mcp_call._scope_arguments("context.pack", arguments, {"agent": "claude-code"}, False)
    assert arguments["attention_slot"] is False

    out = _start(world, **{k: v for k, v in arguments.items() if k != "session_block"})

    rendered = lean_pack(out.model_dump(mode="json"))["rendered"]
    assert out.out_of_date is None
    assert "memory:home/m1" in rendered and "memory:home/m2" in rendered
    assert _out_of_date(1) in rendered and _out_of_date(2) in rendered


def test_no_header_or_another_mode_starts_no_slot(world: _World, marks: _Marks) -> None:
    """Without the X-Loom-Repo header, or outside a startup pack, the pack is today's."""
    world.rows[HOME] = [marks.mark(_own("m1", "Auth in progress in PR #1."), 1, 5)]
    assert _start(world, repo="").out_of_date is None
    task = _start(world, mode="task", query="auth")
    assert task.out_of_date is None and marks.slot_reads == 0


def test_a_failing_read_keeps_the_listing(
    world: _World, marks: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slot whose read fails is left out and noted; every memory stays listed."""
    world.rows[HOME] = [marks.mark(_own("m1", "Auth in progress in PR #1."), 1, 5)]

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("ref store down")

    monkeypatch.setattr(event_refs_store, "cued_in_namespace", broken)
    out = _start(world)
    assert out.out_of_date is None
    assert _keys(out.sections["memories"]) == ["m1"]
    assert any(d.startswith("context.pack: out_of_date_unread") for d in world.degraded)


def test_registry_unread_keeps_listing_and_no_slot(
    world: _World, marks: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the registry is first read there is no slot and no note: the listing is
    whole and unlabelled."""
    world.rows[HOME] = [marks.mark(_own("m1", "Auth in progress in PR #1."), 1, 5)]
    monkeypatch.setattr(repos, "_registry_loaded", False)

    out = _start(world)

    assert out.out_of_date is None
    assert _keys(out.sections["memories"]) == ["m1"]
    assert "(out of date:" not in out.sections["memories"]
    assert not any("out_of_date" in d or "code_links_unverified" in d for d in world.degraded)


def test_slot_coverage_hides_unreadable_entry(world: _World, marks: _Marks) -> None:
    """A header naming a restricted entry the caller may not read answers as a
    repository no entry names: `repo_not_indexed` with only the tag, no host, no name and
    no marked memory read. A grant read that fails gives no slot, and the listing stays
    whole."""
    secret = repo_entry(
        SECRET,
        "code-secret",
        "git.example.internal/acme/secret",
        classification="restricted",
    )
    marks.index(repo_entry(WIDGETS, TRUNK, "acme/widgets"), secret)
    marks.reach["code-secret"] = False
    marks.cued = True
    world.rows[HOME] = [
        marks.mark(
            _own("s1", "Rotation in progress in PR #7.", tags=[SECRET_TAG]),
            7,
            8,
            cns="code-secret",
        )
    ]

    hidden = _slot(repo=SECRET_TAG).slot
    unknown = _slot(repo=NOWHERE_TAG).slot
    assert hidden.items == [] and hidden.total == 0 and marks.slot_reads == 0
    assert hidden.coverage.cause == "repo_not_indexed" and hidden.coverage.repo == ""
    assert hidden.coverage.model_dump(exclude={"repo_tag", "line"}) == unknown.coverage.model_dump(
        exclude={"repo_tag", "line"}
    )
    shown = json.dumps([hidden.coverage.model_dump(), hidden.gap.model_dump()])
    assert "git.example.internal" not in shown and "secret" not in shown
    assert marks.cued_reads[0] == [SECRET_TAG]  # the restricted trunk's refs are never read

    marks.reach["code-secret"] = None
    failed = _slot(repo=SECRET_TAG)
    assert failed.slot is None
    assert "identity: code_links_unverified" in failed.degraded
    out = _start(world, repo=SECRET_TAG)
    assert out.out_of_date is None and _keys(out.sections["memories"]) == ["s1"]


def test_single_user_lists_rows_without_actor(
    world: _World, marks: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without sign-in a direct write records no writer and every memory is the one
    user's: slot 1 lists it, and its keep names the actor the user's agent writes as. With
    sign-in a memory that records no writer is nobody's, in the caller's own namespace
    too, and the keep names no actor."""
    marks.mark(_own("nobody", "Auth refactor in progress in PR #1.", actor=""), 1, 5)

    serve(monkeypatch)
    alone = _slot(signed_in=False).slot
    assert [i.memory_key for i in alone.items] == ["nobody"]
    assert 'actor "process:you"' in alone.instruction

    monkeypatch.setattr(settings, "identity_provider", "gateway")
    monkeypatch.setattr(settings, "auth_required", True)
    for own in (False, True):
        marks.own_namespace = own
        assert _slot().slot.total == 0
    marks.mark(_own("mine", "Login in progress in PR #2."), 2, 6)
    signed = _slot().slot
    assert [i.memory_key for i in signed.items] == ["mine"]
    assert "actor" not in signed.instruction


def test_own_marks_carry_no_someone_else_clause_without_sign_in(
    world: _World, marks: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without sign-in, three own marked memories with no writer: two print in slot 1,
    and the third stays in the listing with `by=unknown`, its label and a legend that
    does not call it a teammate's; a task pack that finds it, as prompt recall asks,
    prints the same legend."""
    serve(monkeypatch)
    world.rows[HOME] = [
        marks.mark(
            _own(f"m{n}", f"Auth step {n} in progress in PR #{n}.", day=n, actor=""), n, n + 4
        )
        for n in range(1, 4)
    ]

    out = _start(world, signed_in=False)

    assert [i.memory_key for i in out.out_of_date.items] == ["m3", "m2"]
    listing = out.sections["memories"].splitlines()
    assert listing[0] == f"{served_label.OUT_OF_DATE_PART}."
    assert listing[1].startswith("- [memory:home/m1 by=unknown ")
    assert _out_of_date(1) in listing[1]

    world.search_answers(home=[_hit(HOME, "m1", "Auth step 1 in progress in PR #1.")])
    recall = _start(world, signed_in=False, mode="task", query="auth step")
    assert served_label.OTHERS_CLAUSE not in recall.sections["memories"]


def test_slot_survives_checked_pack_render(
    world: _World, marks: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slot is resolved before any render: the current render and the fallback one a
    stale stack forces both carry it, and its memories are in none of the sections."""
    rows = [
        marks.mark(_own(f"m{n}", f"Auth step {n} in progress in PR #{n}.", day=n), n, n + 4)
        for n in range(1, 4)
    ]
    world.rows[HOME] = rows
    pins = [_pin(r.memory_key, json.loads(r.value), actor=ME, event=_flag()) for r in rows]
    for fresh in (True, False):
        _stale_stack(monkeypatch, pins, fresh=fresh)
        out = _start(world)
        assert [i.memory_key for i in out.out_of_date.items] == ["m3", "m2"], fresh
        stack = out.sections["memory_stack"]
        assert "pinned/m1" in stack and "pinned/m2" not in stack and "pinned/m3" not in stack
        assert out.section_meta["memory_stack"]["source_count"] == 1, fresh
        assert _keys(out.sections["memories"]) == ["m1"]


def _stale_stack(
    monkeypatch: pytest.MonkeyPatch, entries: list[_StackEntry], *, fresh: bool
) -> None:
    """A checked `memory_stack` of `entries`; one that is not `fresh` makes the pack
    render its fallback."""
    from server.memory.app import stack

    output = MemoryStackOutput(
        entries=entries,
        tokens_used=sum(e.tokens for e in entries),
        tokens_budget=900,
        truncated=False,
        section_counts={"pinned": len(entries)},
    )

    @dataclass
    class _Checked(checked_pack_fakes._OrdinaryStack):
        def fresh(self) -> bool:
            return fresh

        def discard(self) -> None:
            return None

    async def run(input: Any, plan: Any) -> Any:
        return _Checked(output)

    checked_pack_fakes.install_ordinary_pack(monkeypatch)
    monkeypatch.setattr(stack, "run_checked_stack", run)


# --- slot 6: the coverage gap ------------------------------------------------------------


def test_no_gap_without_cued_refs(
    world: _World, marks: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing listed and PR history off: no gap while no memory here names this
    repository's PRs or issues, since nothing would be checked anyway; one cued ref and
    the gap is set. S8 reads the readable trunk and the tag."""
    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    first = _slot().slot
    assert first.items == [] and first.gap is None
    assert first.coverage.cause == "pr_history_off"
    assert marks.cued_reads == [[TRUNK, WIDGETS_TAG]]

    marks.cued = True
    gap = _slot().slot.gap
    assert gap is not None and gap.once is False
    assert (gap.state, gap.feature, gap.cause) == ("off", "out-of-date checks", "PR history is off")


INTERNAL = "https://git.example.internal/acme/widgets.git"


@pytest.mark.parametrize(
    ("cause", "remote", "entry"),
    [
        ("forge_unsupported", INTERNAL, {}),
        ("forge_merged_only", INTERNAL, {"forge": "git"}),
        ("forge_merged_only", INTERNAL, {"forge": "forgejo"}),
        ("awaiting_first_index", WIDGETS, {"source": "operator"}),
        ("added_without_token", WIDGETS, {"github_token": ""}),
    ],
)
def test_no_gap_for_nothing_to_do_causes(
    world: _World,
    marks: _Marks,
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
    remote: str,
    entry: dict[str, Any],
) -> None:
    """A cause nobody can fix never takes a line, with a cued ref present; the coverage
    still names it."""
    marks.index(replace(repo_entry(remote, TRUNK, "acme/widgets"), **entry))
    marks.cued = True

    async def no_head(org: str, namespace: str) -> str:
        return ""

    monkeypatch.setattr("server.code.app.event_coverage.indexed_head", no_head)
    slot = _slot(repo=repo_tag(remote)).slot
    assert slot.gap is None and slot.coverage.cause == cause


def test_gap_once_without_any_repository(world: _World, marks: _Marks) -> None:
    """In an org that indexes no repository no ref can name one, so S8 is not run: the
    `repo_not_indexed` gap is shown once per namespace and cause."""
    marks.index()
    slot = _slot().slot
    assert slot.coverage.cause == "repo_not_indexed" and slot.coverage.repo_tag == WIDGETS_TAG
    assert slot.gap is not None and slot.gap.once is True
    assert slot.gap.fix == "tell the user, and index it only at their request (code.repo.add)"
    assert marks.cued_reads == []


def test_link_worker_off_gap_needs_no_cued_ref(
    world: _World, marks: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the link worker off no ref is ever written, so S8 is not run and the gap is
    shown once; with PR history off too, its gap is the one shown, also once."""
    monkeypatch.setattr(settings, "memory_code_links_enabled", False)
    gap = _slot().slot.gap
    assert gap is not None and gap.once is True
    assert gap.fix == "the Loom operator sets LOOM_MEMORY_CODE_LINKS_ENABLED=true"

    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    gap = _slot().slot.gap
    assert gap is not None and gap.once is True
    assert gap.fix == "the Loom operator sets LOOM_CODE_PR_HISTORY_ENABLED=true"
    assert marks.cued_reads == []


def test_gap_without_sign_in_names_the_operator(
    world: _World, marks: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gap's fix is the operator's whatever the sign-in mode: without sign-in and
    with a platform admin's token alike."""
    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    marks.cued = True
    fix = "the Loom operator sets LOOM_CODE_PR_HISTORY_ENABLED=true"

    serve(monkeypatch)
    alone = _slot(signed_in=False)
    assert alone.slot.gap.fix == fix and not alone.degraded

    monkeypatch.setattr(settings, "identity_provider", "gateway")
    monkeypatch.setattr(settings, "auth_required", True)

    async def admin_read() -> Any:
        with acting_as(_caller(Role.PLATFORM_ADMIN)):
            return await event_ref_reads.out_of_date_slot("o", HOME, repo_tag=WIDGETS_TAG)

    admin = _in_checkout(lambda: asyncio.run(admin_read()))
    assert admin.gap.fix == fix


# --- slot 1 under a read scope ---------------------------------------------------------------

BACKEND = "process:backend"
OTHERS_KEY, OTHERS_TEXT = "a/visa-renewal", "User A visa renewal in progress in PR #1."
SHORT_INSTRUCTION = (
    "Before relying on {them}, or at the end of the task, ask the user once whether to "
    "update, delete or keep {each}; change nothing without an answer."
)


def backend(**claims: Any) -> AuthInfo:
    """A token of the service account `backend`: every per-user token of one backend
    carries its subject, so each row it writes records the same writer."""
    return principal(org="o", namespaces=(HOME, TRUNK), subject="backend", **claims)


# The five requests narrowed to user-b, as (token claims, body, keys listed, total): a
# pinned token, an `own_user` claim, an `own_session` claim, a pinned token with an
# `own_session` claim, and a namespace-wide token whose request narrows itself.
_USER_B = (["b/old-session", "b/this-session"], 2)
_SESSION_B = (["b/this-session"], 1)
NARROWED = [
    pytest.param({"read_user_id": "user-b"}, {}, *_USER_B, id="pinned"),
    pytest.param({"read_scope": "own_user"}, {"user_id": "user-b"}, *_USER_B, id="own_user"),
    pytest.param(
        {"read_scope": "own_session"},
        {"user_id": "user-b", "session_id": "s-b"},
        *_SESSION_B,
        id="own_session",
    ),
    pytest.param(
        {"read_scope": "own_session", "read_user_id": "user-b"},
        {"session_id": "s-b"},
        *_SESSION_B,
        id="pinned-own_session",
    ),
    pytest.param(
        {}, {"read_scope": "own_user", "user_id": "user-b"}, *_USER_B, id="request-narrows"
    ),
]


def _of(key: str, text: str, user: str, session: str, **fields: Any) -> Any:
    """A memory the backend wrote for `user` in `session`, tagged with the repository."""
    return _own(key, text, **{"actor": BACKEND, "user_id": user, "session_id": session, **fields})


def three_users_memories(marks: _Marks) -> None:
    """Out-of-date memories of two users under one writer: user-a's, and user-b's of two
    sessions. Their PRs merged on 9, 7 and 6 December."""
    marks.mark(_of(OTHERS_KEY, OTHERS_TEXT, "user-a", "s-a"), 1, 9)
    marks.mark(
        _of("b/old-session", "User B cache change in progress in PR #3.", "user-b", "s-old"), 3, 7
    )
    marks.mark(
        _of("b/this-session", "User B retry change in progress in PR #2.", "user-b", "s-b"), 2, 6
    )


def _admitted(auth: AuthInfo, body: dict[str, Any]) -> tuple[ReadFilters, dict[str, Any]]:
    """The read scope the admission gate resolves for `auth` and `body`, and the body
    naming the user (and session) a narrowed scope binds."""
    scope = resolve_read_filters(
        requested=body.get("read_scope"),
        user_id=body.get("user_id"),
        session_id=body.get("session_id"),
        auth=auth,
    )
    if scope.narrowed:
        body = body | {"user_id": scope.user_id}
        if scope.scope == "own_session":
            body = body | {"session_id": scope.session_id}
    return scope, body


def _start_as(world: _World, auth: AuthInfo, **body: Any) -> Any:
    """`_start` by `auth`, under the read scope the gate binds for the request."""
    scope, body = _admitted(auth, body)

    def work() -> Any:
        with acting_as(auth), read_filters_bound(auth, scope):
            return world.pack(**{"attention_slot": True, **body})

    return _in_checkout(work)


def _slot_as(auth: AuthInfo, **body: Any) -> Any:
    """`out_of_date_slot` for HOME by `auth`, under the read scope the gate binds."""
    scope, _ = _admitted(auth, body)

    async def read() -> Any:
        with acting_as(auth), read_filters_bound(auth, scope):
            return await event_ref_reads.out_of_date_slot("o", HOME, repo_tag=WIDGETS_TAG)

    return _in_checkout(lambda: asyncio.run(read()))


@pytest.mark.parametrize(("claims", "body", "keys", "total"), NARROWED)
def test_a_narrowed_request_is_listed_only_memories_inside_its_scope(
    world: _World,
    marks: _Marks,
    claims: dict[str, Any],
    body: dict[str, Any],
    keys: list[str],
    total: int,
) -> None:
    """A request narrowed to one user lists and counts that user's out-of-date memories,
    one narrowed to a session that session's; the answer holds no key or text of a
    memory outside the scope. The refs read and the heads read are each handed the
    request's scope."""
    three_users_memories(marks)
    auth = backend(**claims)

    out = _start_as(world, auth, **body)

    slot = out.out_of_date
    assert [i.memory_key for i in slot.items] == keys
    assert slot.total == total and slot.gap is None
    answer = out.model_dump_json()
    assert OTHERS_KEY not in answer and "User A" not in answer and "id-a/" not in answer
    bound, _ = _admitted(auth, body)
    assert bound.narrowed
    assert marks.ref_scopes == [bound] and marks.head_scopes == [bound]


@pytest.mark.parametrize(("claims", "body", "keys", "total"), NARROWED)
def test_a_narrowed_request_is_named_no_keep_operation(
    world: _World,
    marks: _Marks,
    claims: dict[str, Any],
    body: dict[str, Any],
    keys: list[str],
    total: int,
) -> None:
    """The line under a narrowed request's items says when to ask and names no keep
    operation (a token narrowed that way is refused `memory.verify`); the request's
    scope decides for every form."""
    three_users_memories(marks)

    slot = _start_as(world, backend(**claims), **body).out_of_date

    words = {"them": "it", "each": "it"} if len(keys) == 1 else {"them": "these", "each": "each"}
    assert slot.instruction == SHORT_INSTRUCTION.format(**words)


@pytest.mark.parametrize("body", [{}, {"user_id": "user-b"}], ids=["no-user", "names-a-user"])
def test_a_request_that_reads_the_whole_namespace_is_listed_every_users(
    world: _World, marks: _Marks, body: dict[str, Any]
) -> None:
    """A namespace-wide token, also when its body names a user, lists the newest events
    of every user's memories its subject wrote, counts them all and is told how to keep
    one. The refs read and the heads read are each handed the request's scope, the whole
    namespace (`WHOLE_NAMESPACE` when the body names no user)."""
    three_users_memories(marks)

    slot = _start_as(world, backend(), **body).out_of_date

    assert [i.memory_key for i in slot.items] == [OTHERS_KEY, "b/old-session"]
    assert slot.total == 3
    assert "(keep: loom_op memory.verify with the memory_id" in slot.instruction
    whole = replace(WHOLE_NAMESPACE, user_id=body.get("user_id"))
    assert marks.ref_scopes == [whole] and marks.head_scopes == [whole]


def test_own_namespace_lists_a_narrowed_caller_no_other_users_memory(
    world: _World, marks: _Marks
) -> None:
    """In a namespace that is the caller's own, a memory another subject wrote for a
    third user is listed to a caller that reads the whole namespace and not to one
    pinned to a user."""
    marks.own_namespace = True
    marks.mark(
        _of(
            "c/other-writer",
            "User C billing change in progress in PR #5.",
            "user-c",
            "s-c",
            actor="human:ana",
        ),
        5,
        8,
    )

    pinned = _slot_as(backend(read_user_id="user-b"))
    assert pinned.items == [] and pinned.total == 0

    whole = _slot_as(backend())
    assert [i.memory_key for i in whole.items] == ["c/other-writer"] and whole.total == 1


def test_a_narrowed_request_has_a_gap_only_for_refs_inside_its_scope(
    world: _World, marks: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR history off and nothing listed: a caller pinned to a user whose memories name
    none of the repository's PRs has no gap, though another user's memory names one; a
    caller whose own memory names one has the gap, and so has one that reads the whole
    namespace. The check is handed the request's scope."""
    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    marks.mark(_of(OTHERS_KEY, OTHERS_TEXT, "user-a", "s-a"), 1, 9)
    marks.prs.clear()  # the mirror holds no item, so no memory is out of date
    marks.cued = True

    nothing = _slot_as(backend(read_user_id="user-z"))
    assert nothing.items == [] and nothing.gap is None
    assert nothing.coverage.cause == "pr_history_off"
    assert marks.cued_scopes == [ReadFilters(scope="own_user", user_id="user-z", session_id=None)]

    own = _slot_as(backend(read_user_id="user-a"))
    assert own.items == [] and own.gap is not None and own.gap.cause == "PR history is off"
    whole = _slot_as(backend())
    assert whole.gap is not None and whole.gap.cause == "PR history is off"
    assert [s.narrowed for s in marks.cued_scopes] == [True, True, False]


def test_an_unresolved_scope_reads_no_ref(world: _World, marks: _Marks) -> None:
    """Called outside the transports under a token whose `own_user` scope names no
    user, the slot raises the scope's refusal before a ref or a memory is read."""
    three_users_memories(marks)
    auth = backend(read_scope="own_user")

    async def read() -> Any:
        with acting_as(auth):
            return await event_ref_reads.out_of_date_slot("o", HOME, repo_tag=WIDGETS_TAG)

    with pytest.raises(IdentityIncompleteError):
        _in_checkout(lambda: asyncio.run(read()))
    assert marks.slot_reads == 0 and marks.cued_reads == []


# --- slot 1 and another memory stored under a listed key -------------------------------------

LISTED_TEXT = "User B cache change in progress in PR #3."
KEPT_TEXT = "User B cache change is live."

# Another memory stored under the key slot 1 lists, as (token claims, body, the session of
# the listed memory and the day it was written, the other memory's fields): the user's row
# of the current session for a caller pinned to the user, whose slot lists the older
# session's; another agent's row in the caller's session; a teammate's row for a caller
# that reads the whole namespace; and the user's older row for a caller pinned to the user
# whose slot lists the newest row, which the listing reads first.
SAME_KEY = [
    pytest.param({"read_user_id": "user-b"}, {}, ("s-old", 1), {}, id="own_user"),
    pytest.param(
        {"read_scope": "own_session"},
        {"user_id": "user-b", "session_id": "s-b"},
        ("s-b", 1),
        {"agent": "other-agent"},
        id="own_session",
    ),
    pytest.param(
        {},
        {},
        ("s-b", 1),
        {"user_id": "user-a", "session_id": "s-a", "agent": "other-agent", "actor": "human:ana"},
        id="namespace",
    ),
    pytest.param({"read_user_id": "user-b"}, {}, ("s-new", 4), {}, id="listed_newest"),
]


@pytest.mark.parametrize(("claims", "body", "listed_row", "other"), SAME_KEY)
def test_another_memory_under_a_listed_key_stays_in_the_listing(
    world: _World,
    marks: _Marks,
    claims: dict[str, Any],
    body: dict[str, Any],
    listed_row: tuple[str, int],
    other: dict[str, Any],
) -> None:
    """Slot 1 lists one memory by its id. Another memory stored under the same key prints
    in the listing beside the other key, and the listed memory's text is in the slot
    alone. The listing keeps one row a key, newest first: where the listed memory is the
    newest row, the key's place goes to the other memory because the listed one leaves by
    its id."""
    session, day = listed_row
    listed = marks.mark(
        _of("b/status", LISTED_TEXT, "user-b", session, memory_id="id-listed", day=day), 3, 7
    )
    kept = _of("b/status", KEPT_TEXT, "user-b", "s-b", memory_id="id-kept", day=2, **other)
    world.rows[HOME] = [
        listed,
        kept,
        _of("b/deploys", "Deploys are Tue/Thu.", "user-b", "s-b", day=3),
    ]

    out = _start_as(world, backend(**claims), **body)

    (item,) = out.out_of_date.items
    assert (item.memory_key, item.memory_id) == ("b/status", "id-listed")
    assert LISTED_TEXT in item.line
    listing = out.sections["memories"]
    assert _keys(listing) == ["b/deploys", "b/status"]
    assert KEPT_TEXT in listing and LISTED_TEXT not in listing


def _hit_of(key: str, text: str, memory_id: str, **fields: Any) -> Any:
    """A home hit whose guidance read found the row it was served from."""
    hit = _hit(HOME, key, text, **fields)
    hit._memory_id = memory_id
    return hit


def test_a_hit_of_another_memory_under_a_listed_key_stays(world: _World, marks: _Marks) -> None:
    """A startup pack with a query whose search finds two memories under one key, each
    hit holding the id of its row: the one slot 1 lists is in no section, and the other
    prints in `memories`, or in `decisions` when it is a decision."""
    marks.mark(_own("status", "Cache change in progress in PR #1.", memory_id="id-listed"), 1, 5)
    marks.mark(
        _own(
            "choice",
            "We keep JWTs until PR #2 lands.",
            memory_id="id-listed-choice",
            memory_type="decision",
        ),
        2,
        6,
    )
    world.search_answers(
        home=[
            _hit_of("status", "Cache change in progress in PR #1.", "id-listed"),
            _hit_of("status", "Cache change is live.", "id-kept"),
            _hit_of(
                "choice",
                "We keep JWTs until PR #2 lands.",
                "id-listed-choice",
                memory_type="decision",
            ),
            _hit_of(
                "choice", "We moved to opaque tokens.", "id-kept-choice", memory_type="decision"
            ),
        ]
    )

    out = _start(world, query="cache change")

    assert [(i.memory_key, i.memory_id) for i in out.out_of_date.items] == [
        ("choice", "id-listed-choice"),
        ("status", "id-listed"),
    ]
    memories, decisions = out.sections["memories"], out.sections["decisions"]
    assert "Cache change is live." in memories and "in progress in PR #1" not in memories
    assert "We moved to opaque tokens." in decisions and "until PR #2 lands" not in decisions


def test_a_pin_of_another_memory_under_a_listed_key_stays_in_the_stack(
    world: _World, marks: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `memory_stack` section holds the pin of another memory stored under a key slot
    1 lists, and not the pin of the listed memory."""
    marks.mark(_own("status", "Cache change in progress in PR #1.", memory_id="id-listed"), 1, 5)

    def pin(text: str, memory_id: str) -> _StackEntry:
        entry = _pin("status", text, actor=ME, event=None)
        entry._memory_id = memory_id
        return entry

    _stack(
        monkeypatch,
        pin("Cache change in progress in PR #1.", "id-listed"),
        pin("Cache change is live.", "id-kept"),
        _pin("deploys", "Deploys are Tue/Thu.", actor=ME, event=None),
    )

    out = _start(world)

    assert [(i.memory_key, i.memory_id) for i in out.out_of_date.items] == [("status", "id-listed")]
    assert out.sections["memory_stack"].splitlines() == [
        f"- [pinned/status by={ME}] Cache change is live.",
        f"- [pinned/deploys by={ME}] Deploys are Tue/Thu.",
    ]
