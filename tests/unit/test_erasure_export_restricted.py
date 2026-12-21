"""`erasure.export`: who may export what (a namespace export is authorized against the
namespace itself; a subject export excludes the restricted namespaces the caller may not
read), and the reads behind each section, the conversation sections' byte budget,
labelling and audit included."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.ch_params import fits
from server.core.errors import AuthInsufficientError
from server.erasure.api.erasure import ErasureExportInput
from server.erasure.app import handlers as h
from server.erasure.store import exports as store_exports
from server.erasure.store.exports import Shown
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, ddl, run

ORG, PRIV, STD = "clickhouse", "tracker-ops-restricted", "support-bot"
# The handler's memory read, which the `exports` fixture replaces.
_EXPORT_MEMORY = h._export_memory


@pytest.fixture
def exports(monkeypatch):
    async def _mem(org, scope_type, scope_value, *, include_tombstoned, limit, shown):
        rows = [{"namespace": STD, "value": "ok"}, {"namespace": PRIV, "value": "SECRET"}]
        kept = [r for r in rows if _visible(shown, r["namespace"])][:limit]
        return kept, len(kept), False

    async def _empty(org, scope_type, scope_value, *, limit, shown):
        return ([], 0, False)

    monkeypatch.setattr(h, "_export_memory", _mem)
    monkeypatch.setattr(h, "_export_knowledge", _empty)

    async def _no_turns(*_a, **_k):
        return [], False

    async def _no_threads(*_a, **_k):
        return []

    monkeypatch.setattr(h.erasure_exports, "export_conversations", _no_turns)
    monkeypatch.setattr(h.erasure_exports, "export_conversation_threads", _no_threads)
    monkeypatch.setattr(h, "_export_agent_events", _empty)
    monkeypatch.setattr(h, "_export_audit_log", _empty)

    async def _emit(**kw):
        return "h"

    monkeypatch.setattr(h.audit, "emit", _emit)
    import server.code.domain.index.repos as repos

    monkeypatch.setattr(repos, "configured_repos", list)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset({PRIV}))
    grants = {}

    async def _grant(org, ns, subject):
        return grants.get((org, ns, subject))

    monkeypatch.setattr(authz, "grant_role_for", _grant)
    yield grants
    nc.reset()
    set_current_auth(None)


def _admin(*names, role=Role.ADMIN):
    return AuthInfo(
        subject="ops@x",
        org=ORG,
        namespaces=tuple(names),
        roles=(role,),
        is_service_account=False,
    )


@pytest.mark.asyncio
async def test_namespace_export_of_a_restricted_namespace_needs_the_two_factors(exports) -> None:
    set_current_auth(_admin("*"))
    with pytest.raises(AuthInsufficientError):
        await h.handle_erasure_export(
            ErasureExportInput(org=ORG, scope_type="namespace", scope_value=PRIV, requester="ops@x")
        )
    exports[(ORG, PRIV, "ops@x")] = Role.ADMIN
    set_current_auth(_admin(PRIV))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="namespace", scope_value=PRIV, requester="ops@x")
    )
    assert out.counts["memory"] == 2


@pytest.mark.asyncio
async def test_subject_export_drops_unreadable_restricted_rows(exports) -> None:
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    rows = out.memory.rows
    assert [r["namespace"] for r in rows] == [STD] and out.counts["memory"] == 1
    exports[(ORG, PRIV, "ops@x")] = Role.VIEWER
    set_current_auth(_admin(PRIV, role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    assert out.counts["memory"] == 2


@pytest.mark.asyncio
async def test_a_subject_export_leaves_out_a_repository_an_org_admins_reach_does_not_cover(
    exports, monkeypatch
) -> None:
    """An org admin signed in itself reads the org by its reach, which covers no
    repository: its user export leaves out a repository's rows unless its claim, a grant
    or org-wide readability admits it there. A `*` claim reads it."""
    import server.code.domain.index.repos as repos
    from tests.unit.code_fixtures import repo_config

    closed = repo_config(org=ORG, namespace="code-closed", repo="acme/closed")
    monkeypatch.setattr(repos, "config_entries", lambda: [closed])
    monkeypatch.setattr(
        repos, "config_entry", lambda o, ns: closed if (o, ns) == (ORG, "code-closed") else None
    )

    async def _mem(org, scope_type, scope_value, *, include_tombstoned, limit, shown):
        rows = [{"namespace": STD, "value": "ok"}, {"namespace": "code-closed", "value": "X"}]
        kept = [r for r in rows if _visible(shown, r["namespace"])][:limit]
        return kept, len(kept), False

    monkeypatch.setattr(h, "_export_memory", _mem)
    export = ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    set_current_auth(_admin("ops", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(export)
    assert [r["namespace"] for r in out.memory.rows] == [STD]
    exports[(ORG, "code-closed", "ops@x")] = Role.VIEWER  # a grant admits it
    set_current_auth(_admin("ops", "code-closed", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(export)
    assert [r["namespace"] for r in out.memory.rows] == [STD, "code-closed"]
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(export)
    assert [r["namespace"] for r in out.memory.rows] == [STD, "code-closed"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_list_export_shows_no_row_of_a_namespace_hidden_from_the_caller(
    exports, monkeypatch
) -> None:
    """Run on clickhouse-local, through the handler's own memory read: a namespace list is
    read as a user export is, so a restricted name the org admin holds no grant on and a
    collection it cannot read export no row, and a hidden set that could not be read
    refuses with a retryable 403 before any read."""
    import json
    from unittest.mock import AsyncMock

    from server.auth import sharing
    from server.core import pg

    named = [STD, PRIV, "col-team", "col-other"]
    reads: list[str] = []

    class _Local:
        async def query_all(self, sql, params=None, **_k):
            reads.append(sql)
            values = ", ".join(
                f"('{ORG}', '{ns}', 'a', 'u1', '-', 'k', '\"v\"', 1)" for ns in named
            )
            insert = (
                "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id,"
                f" memory_key, value, version) VALUES {values}"
            )
            return run([ddl("memory"), insert], sql, params)

    monkeypatch.setattr(h, "_export_memory", _EXPORT_MEMORY)
    monkeypatch.setattr(store_exports, "_default_client", lambda: _Local())
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=["col-team"]))
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    export = ErasureExportInput(
        org=ORG, scope_type="namespace_list", scope_value=json.dumps(named), requester="ops@x"
    )
    out = await h.handle_erasure_export(export)
    assert sorted(r["namespace"] for r in out.memory.rows) == sorted([STD, "col-team"])
    assert out.counts["memory"] == 2 and len(reads) == 1

    async def _unread(org):
        return ["*"]

    monkeypatch.setattr(h.auth_context, "org_wide_read_hidden", _unread)
    with pytest.raises(AuthInsufficientError) as refused:
        await h.handle_erasure_export(export)
    assert refused.value.to_detail()["retryable"] is True
    assert len(reads) == 1


@pytest.mark.asyncio
async def test_an_export_names_a_copys_source_only_to_a_reader_of_it(exports, monkeypatch) -> None:
    """An admin of the destination who does not read `vault` exports the ledger and audit
    rows of copies made from it. Fails when either section names `vault`, in a copy's
    arguments, a run's answer or an audit subject, or blanks a source the caller reads."""
    import json

    def ledger(op, **args):
        return {"operation": op, "namespace": STD, "args": args}

    copied = ledger("memory.copy_to", from_namespace="vault", memory_key="k")
    ran = ledger("memory.copy_rule.run", out_from_namespace="vault", rule_id="r")
    own = ledger("memory.copy_to", from_namespace=STD, memory_key="k")

    async def _events(org, scope_type, scope_value, *, limit, shown):
        return [copied, ran, own], 3, False

    subject = {"from_namespace": "vault", "to_namespace": STD, "memory_key": "k"}

    async def _audit(org, scope_type, scope_value, *, limit, shown):
        rows = [{"event_type": "memory.copy_to", "subject": json.dumps(subject)}]
        return rows, 1, False

    monkeypatch.setattr(h, "_export_agent_events", _events)
    monkeypatch.setattr(h, "_export_audit_log", _audit)
    set_current_auth(_admin(STD))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="namespace", scope_value=STD, requester="ops@x")
    )
    assert [r["args"] for r in out.agent_events.rows] == [
        {"from_namespace": "", "memory_key": "k"},
        {"out_from_namespace": "", "rule_id": "r"},
        {"from_namespace": STD, "memory_key": "k"},
    ]
    [audited] = out.audit_log.rows
    assert json.loads(str(audited["subject"])) == {**subject, "from_namespace": ""}
    assert "vault" not in out.model_dump_json()


@pytest.mark.asyncio
async def test_an_export_names_a_forks_original_only_to_a_reader_of_it(
    exports, monkeypatch
) -> None:
    """A fork's ledger row is filed under the fork's namespace and keeps the original's in
    `from_namespace`. Fails when an admin of the fork's namespace who does not read
    `vault` exports that name, or when the name of an original it reads is withheld."""

    def forked(original):
        args = {"from_namespace": original, "name": "deploy"}
        return {"operation": "skill.fork", "namespace": STD, "args": args}

    async def _events(org, scope_type, scope_value, *, limit, shown):
        return [forked("vault"), forked("handbook")], 2, False

    monkeypatch.setattr(h, "_export_agent_events", _events)
    set_current_auth(_admin(STD, "handbook"))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="namespace", scope_value=STD, requester="ops@x")
    )
    assert [r["args"] for r in out.agent_events.rows] == [
        {"from_namespace": "", "name": "deploy"},
        {"from_namespace": "handbook", "name": "deploy"},
    ]


@pytest.mark.asyncio
async def test_a_subject_export_needs_org_admin_like_the_erasure(exports) -> None:
    """erasure.request refuses a user_id erasure to a namespace ADMIN; exporting everything
    held about that user across the org is refused to the same caller."""
    from server.core.errors import AuthInsufficientError

    set_current_auth(_admin("*"))
    with pytest.raises(AuthInsufficientError):
        await h.handle_erasure_export(
            ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
        )


@pytest.mark.asyncio
async def test_an_export_of_dash_reads_its_audit_rows_as_an_org_wide_read_shows_them(
    exports, monkeypatch
) -> None:
    """An export of `-` reads the org's own audit rows, where the erasures that span
    namespaces file theirs: it leaves out what an org-wide read hides from the caller, the
    restricted namespaces the restricted gate does not admit it to and the collections it
    cannot read; a platform admin reads every collection. Another namespace's export is
    read as the namespace's own."""
    from unittest.mock import AsyncMock

    from server.auth import sharing

    read: list[Shown] = []

    async def _audit(org, scope_type, scope_value, *, limit, shown):
        read.append(shown)
        return [], 0, False

    monkeypatch.setattr(h, "_export_audit_log", _audit)
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=["col-team"]))
    platform = AuthInfo(
        subject="root", org=ORG, namespaces=("*",), roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )  # fmt: skip
    for auth, scope_value, shown in (
        (_admin("*", role=Role.ORG_ADMIN), "-", Shown(hidden=(PRIV,), collections=("col-team",))),
        (_admin("*"), "-", Shown(hidden=(PRIV,), collections=("col-team",))),
        (platform, "-", Shown(hidden=(PRIV,))),
        (_admin("*", role=Role.ORG_ADMIN), STD, Shown()),
    ):
        set_current_auth(auth)
        await h.handle_erasure_export(
            ErasureExportInput(
                org=ORG, scope_type="namespace", scope_value=scope_value, requester="ops@x"
            )
        )
        assert read.pop() == shown, (auth.subject, auth.roles, scope_value)


@pytest.mark.asyncio
async def test_auth_disabled_exports_everything(exports) -> None:
    set_current_auth(None)
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    assert out.counts["memory"] == 2


@pytest.mark.asyncio
async def test_the_export_audits_each_high_row_it_serves(exports, monkeypatch) -> None:
    def row(ns: str, key: str, sensitivity: str) -> dict:
        return {
            "namespace": ns,
            "memory_key": key,
            "memory_id": f"id-{key}",
            "version": 1,
            "sensitivity": sensitivity,
            "value": "v",
        }

    async def _mem(*_a, shown, **_k):
        rows = [row(STD, "plain", ""), row(STD, "vault", "high"), row(PRIV, "hidden", "high")]
        kept = [r for r in rows if _visible(shown, r["namespace"])]
        return kept, len(kept), False

    audited: list[tuple[str, list[str]]] = []

    async def _emit_many(event, **kw):
        audited.append((kw["namespace"], [s["memory_key"] for s in kw["subjects"]]))

    monkeypatch.setattr(h, "_export_memory", _mem)
    monkeypatch.setattr(h.audit, "emit_many", _emit_many)
    # An org admin with no grant on the restricted namespace: its rows are not served,
    # so they are not audited as read either.
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    assert [r["memory_key"] for r in out.memory.rows] == ["plain", "vault"]
    assert audited == [(STD, ["vault"])]


@pytest.mark.asyncio
async def test_a_user_export_carries_their_personal_collection_and_no_other_unread_one(
    exports, monkeypatch
) -> None:
    from server.core.principals import personal_name

    mine, theirs = personal_name(ORG, "user:u1"), personal_name(ORG, "user:u2")

    async def _mem(org, scope_type, scope_value, *, include_tombstoned, limit, shown):
        rows = [{"namespace": ns, "value": ns} for ns in (STD, mine, theirs, "col-hr")]
        kept = [r for r in rows if _visible(shown, r["namespace"])][:limit]
        return kept, len(kept), False

    async def _readable(auth, org):
        return []

    monkeypatch.setattr(h, "_export_memory", _mem)
    monkeypatch.setattr(h.sharing, "readable", _readable)
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    assert [r["namespace"] for r in out.memory.rows] == [STD, mine]
    assert out.counts["memory"] == 2


@pytest.mark.asyncio
async def test_a_user_export_carries_their_conversation_rows_and_audits_the_high_ones(
    exports, monkeypatch
) -> None:
    """A user's turns and saved messages are exported, a row of a restricted namespace
    the caller may not read is not, and each one whose text reads as high is
    labelled 'high' and audited as served."""
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    seen_as_of: list[datetime] = []

    async def _conversations(
        org, scope_type, scope_value, *, include_tombstoned, limit, max_bytes, as_of, shown
    ):
        assert scope_type == "user_id" and scope_value == "u1" and include_tombstoned
        assert max_bytes == h.settings.erasure_export_conversation_max_bytes
        seen_as_of.append(as_of)
        stored = [
            _turn(STD, "m-saved", "the renewal clause", saved=True),
            _turn(STD, "m-turn", f"my key is {key}"),
            # A saved turn whose content is plain and whose reasoning holds a key.
            _turn(STD, "m-reasoned", "plain", saved=True, reasoning=f"use {key}"),
            _turn(PRIV, "m-hidden", "restricted", saved=True),
        ]
        return [r for r in stored if _visible(shown, r["namespace"])][:limit], False

    async def _threads(org, scope_type, scope_value, *, include_tombstoned, limit, shown):
        thread = {"namespace": STD, "agent": "bot", "metadata": "{}"}
        return [
            {**thread, "thread_id": "t1", "title": "Renewal"},
            {**thread, "thread_id": "t2", "title": f"key {key}"},
        ]

    audited: list[tuple[str, list[dict]]] = []

    async def _emit_many(event, **kw):
        audited.append((kw["namespace"], kw["subjects"]))

    monkeypatch.setattr(h.erasure_exports, "export_conversations", _conversations)
    monkeypatch.setattr(h.erasure_exports, "export_conversation_threads", _threads)
    monkeypatch.setattr(h.audit, "emit_many", _emit_many)
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    # Turns are read as of the moment the archive is stamped with.
    assert seen_as_of == [out.exported_at]
    rows = out.conversations.rows
    assert [(r["msg_id"], r["is_saved"], r["sensitivity"]) for r in rows] == [
        ("m-saved", True, ""),
        ("m-turn", False, "high"),
        ("m-reasoned", True, "high"),
    ]
    assert out.counts["conversations"] == 3 and not out.conversations.truncated
    threads = out.conversation_threads.rows
    assert [(t["thread_id"], t["sensitivity"]) for t in threads] == [("t1", ""), ("t2", "high")]
    assert out.counts["conversation_threads"] == 2
    assert audited == [
        (
            STD,
            [
                {"agent": "bot", "thread_id": "t1", "msg_id": "m-turn"},
                {"agent": "bot", "thread_id": "t1", "msg_id": "m-reasoned"},
            ],
        ),
        (STD, [{"agent": "bot", "thread_id": "t2"}]),
    ]


@pytest.mark.asyncio
async def test_a_namespace_export_marks_conversations_truncated_past_the_byte_budget(
    exports, monkeypatch
) -> None:
    """A namespace export reads the namespace's turns; when the read stopped at the byte
    budget the section says so, though it holds fewer rows than `section_limit`."""

    async def _conversations(
        org, scope_type, scope_value, *, include_tombstoned, limit, max_bytes, as_of, shown
    ):
        assert (scope_type, scope_value, limit) == ("namespace", STD, 10)
        return [_turn(STD, "m-1", "first")], True

    monkeypatch.setattr(h.erasure_exports, "export_conversations", _conversations)
    set_current_auth(_admin(STD))
    out = await h.handle_erasure_export(
        ErasureExportInput(
            org=ORG, scope_type="namespace", scope_value=STD, requester="ops@x", section_limit=10
        )
    )
    assert [r["msg_id"] for r in out.conversations.rows] == ["m-1"]
    assert out.counts["conversations"] == 1 and out.conversations.truncated


@pytest.mark.asyncio
async def test_the_exported_audit_row_names_the_token_not_the_body(exports, monkeypatch) -> None:
    emitted: list[dict] = []

    async def _emit(**kw):
        emitted.append(kw)
        return "h"

    monkeypatch.setattr(h.audit, "emit", _emit)
    set_current_auth(_admin(STD))
    await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="namespace", scope_value=STD, requester="dpo@y")
    )
    (row,) = [e for e in emitted if e["event_type"] == "erasure.exported"]
    assert row["actor"] == "human:ops@x"
    assert row["subject"]["requester"] == "dpo@y"


def _turn(ns: str, msg_id: str, content: str, *, saved: bool = False, reasoning: str = "") -> dict:
    return {
        "namespace": ns,
        "agent": "bot",
        "thread_id": "t1",
        "msg_id": msg_id,
        "content": content,
        "reasoning": reasoning,
        "metadata": "{}",
        "is_saved": saved,
    }


def _visible(shown, namespace: str) -> bool:
    """What `Shown.clause()` keeps, for the fakes above."""
    if namespace in shown.hidden:
        return False
    return (
        shown.collections is None
        or not namespace.startswith("col-")
        or (namespace in shown.collections)
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("shown", "first"),
    [
        (Shown(hidden=(PRIV,), collections=("col-me-1",)), "col-me-1"),
        (Shown(), "col-a-hidden"),  # a platform admin: nothing left out
    ],
)
def test_an_export_leaves_out_what_it_may_not_show_before_its_limit(shown, first) -> None:
    """Run on clickhouse-local: a hidden collection's chunk sorts first, and the
    page of one still holds the visible chunk after it."""

    class _Local:
        async def query_all(self, sql, params=None, **_k):
            names = ", ".join(f"'{ns}'" for ns in ("col-a-hidden", "col-me-1", PRIV, STD))
            insert = (
                "INSERT INTO loom.chunks (org, namespace, user_id, source_uri, chunk_idx,"
                f" content, context, embedding) SELECT '{ORG}', ns, 'u1', 'doc', 0, 'text', 'Doc',"
                f" arrayWithConstant(3072, toBFloat16(0)) FROM (SELECT arrayJoin([{names}]) AS ns)"
            )
            # The table's vector column uses the codec the migration enables.
            setup = ["SET enable_quantized_codec = 1", ddl("chunks"), insert]
            return run(setup, sql, params)

    got = asyncio.run(
        store_exports.export_knowledge(ORG, "user_id", "u1", limit=1, shown=shown, ch=_Local())
    )
    assert [r["namespace"] for r in got] == [first]
    assert got[0]["context"] == "Doc"  # the chunk's stored context is exported with it


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_export_leaves_out_more_hidden_namespaces_than_one_parameter_carries(tmp_path) -> None:
    """1,100 hidden names, longer together than one parameter may be: the clause binds
    them in parameters that each fit and together hold every name once, and a read, by a
    client that refuses a longer parameter, holds the readable namespace's row and
    neither the first hidden name's nor the last's. Fails when the list is bound whole,
    and when a name in a later parameter is exported."""
    many = tuple(f"r{i:063d}" for i in range(1100))
    shown = Shown(hidden=many)
    sql, params = shown.clause()
    bound = [part for name, part in params.items() if name.startswith("shown_hidden")]
    assert not fits(many) and len(bound) == 2 and all(fits(part) for part in bound)
    assert [name for part in bound for name in part] == list(many)

    values = ", ".join(
        f"(now64(3), '{ORG}', '{ns}', 'memory.set', 'user u1')" for ns in (many[0], STD, many[-1])
    )
    ch = FieldBoundCH(
        tmp_path,
        ddl("audit_log"),
        f"INSERT INTO loom.audit_log (ts, org, namespace, event_type, subject) VALUES {values}",
    )
    got = asyncio.run(
        store_exports.export_audit_by_subject_substring(ORG, "u1", limit=10, shown=shown, ch=ch)
    )
    assert [r["namespace"] for r in got] == [STD]
    assert ch.statements == 1


_TURNS = (
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id,"
    " role, content, user_id, ts, is_saved, saved_at, tombstoned_at) VALUES"
    f" ('{ORG}', '{STD}', 'bot', 't1', 'm-saved', 'user', 'aaaa', 'u1',"
    " '2026-01-01 00:00:01', true, '2026-01-02 00:00:00', NULL),"
    # A sub-second stamp, as a real turn has: the text read must still reach it.
    f" ('{ORG}', '{STD}', 'bot', 't1', 'm-turn', 'assistant', 'bbbb', 'u1',"
    " '2026-01-01 00:00:02.500', false, NULL, NULL),"
    f" ('{ORG}', '{STD}', 'bot', 't1', 'm-gone', 'user', 'cccc', 'u1',"
    " '2026-01-01 00:00:03', false, NULL, '2026-01-03 00:00:00'),"
    f" ('{ORG}', '{STD}', 'bot', 't2', 'm-other', 'user', 'dddd', 'u2',"
    " '2026-01-01 00:00:01', true, '2026-01-02 00:00:00', NULL),"
    f" ('{ORG}', 'col-hidden', 'bot', 't3', 'm-col', 'user', 'eeee', 'u1',"
    " '2026-01-01 00:00:01', true, '2026-01-02 00:00:00', NULL),"
    # Appended after the export started (`_AS_OF`): never read.
    f" ('{ORG}', '{STD}', 'bot', 't1', 'm-later', 'user', 'ffff', 'u1',"
    " '2026-03-01 00:00:00', false, NULL, NULL)"
)
_AS_OF = datetime(2026, 2, 1)
# An org admin who may read no collection.
_NO_COLLECTIONS = Shown(collections=())
# What an org admin with no grant on PRIV and no readable collection is shown.
_HIDING = Shown(hidden=(PRIV,), collections=())


class _LocalTurns:
    """clickhouse-local holding `_TURNS`: six bytes of text a row (content, '{}' metadata).
    Each `ts` comes back as a datetime, as the server's client returns it."""

    async def query_all(self, sql, params=None, **_k):
        rows = run([ddl("conversations"), _TURNS], sql, params)
        return [{**r, "ts": datetime.fromisoformat(r["ts"])} if "ts" in r else r for r in rows]


def _read_turns(
    scope_type: str,
    scope_value: str,
    *,
    include_tombstoned=True,
    max_bytes=1000,
    shown=_NO_COLLECTIONS,
):
    return asyncio.run(
        store_exports.export_conversations(
            ORG,
            scope_type,
            scope_value,
            include_tombstoned=include_tombstoned,
            limit=10,
            max_bytes=max_bytes,
            as_of=_AS_OF,
            shown=shown,
            ch=_LocalTurns(),
        )
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "scope_value", "include_tombstoned", "expected"),
    [
        ("user_id", "u1", True, ["m-saved", "m-turn", "m-gone"]),
        ("user_id", "u1", False, ["m-saved", "m-turn"]),
        ("namespace", STD, True, ["m-saved", "m-turn", "m-gone", "m-other"]),
        ("namespace", STD, False, ["m-saved", "m-turn", "m-other"]),
    ],
)
def test_an_export_reads_the_turns_and_saved_messages_in_scope(
    scope_type, scope_value, include_tombstoned, expected
) -> None:
    """Run on clickhouse-local: the turns and saved messages of the user or namespace, in
    thread order, without another scope's rows or a collection the caller may not read."""
    got, over_budget = _read_turns(scope_type, scope_value, include_tombstoned=include_tombstoned)
    assert [r["msg_id"] for r in got] == expected and not over_budget
    assert "m-later" not in {r["msg_id"] for r in got}  # stamped after `as_of`
    assert "row_bytes" not in got[0] and "bytes_before" not in got[0]
    assert got[0]["is_saved"] is True and got[0]["saved_at"] is not None


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_user_export_reads_the_saved_messages_in_their_own_collection() -> None:
    """Run on clickhouse-local: a saved-only message in the user's personal collection
    (`@me`) is exported once that collection is among those shown, as the handler adds it
    for a user export."""
    got, _ = _read_turns(
        "user_id", "u1", include_tombstoned=False, shown=Shown(collections=("col-hidden",))
    )
    assert [r["msg_id"] for r in got] == ["m-col", "m-saved", "m-turn"]
    assert got[0]["namespace"] == "col-hidden" and got[0]["is_saved"] is True


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("max_bytes", "expected", "over_budget"),
    [
        (1, ["m-saved"], True),  # the first turn is read whatever its size
        (6, ["m-saved"], True),
        (7, ["m-saved", "m-turn"], True),
        (13, ["m-saved", "m-turn", "m-gone"], False),
    ],
)
def test_the_turns_stop_at_the_byte_budget_and_say_so(max_bytes, expected, over_budget) -> None:
    """Run on clickhouse-local: a turn is read while the text before it is under the budget,
    and rows left past it are reported."""
    got, cut = _read_turns("user_id", "u1", max_bytes=max_bytes)
    assert [r["msg_id"] for r in got] == expected
    assert cut is over_budget


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "scope_value", "include_tombstoned", "shown", "expected"),
    [
        ("user_id", "u1", True, _HIDING, [(STD, "t1", "Renewal"), (STD, "t4", "gone")]),
        ("user_id", "u1", False, _HIDING, [(STD, "t1", "Renewal")]),
        (
            "namespace",
            STD,
            False,
            _HIDING,
            [(STD, "t1", "Renewal"), (STD, "t2", "theirs"), (STD, "t3", "moved")],
        ),
        # Shown everything (a platform admin): the restricted and collection threads too.
        (
            "user_id",
            "u1",
            False,
            Shown(),
            [
                ("col-hidden", "t6", "collection"),
                (STD, "t1", "Renewal"),
                (PRIV, "t5", "restricted"),
            ],
        ),
    ],
)
def test_an_export_reads_the_latest_version_of_the_threads_in_scope(
    scope_type, scope_value, include_tombstoned, shown, expected
) -> None:
    """Run on clickhouse-local: one row per thread, its latest version, filtered after the
    latest is chosen (t3 moved from u1 to u2, so u1's export leaves it out), without the
    threads of a restricted namespace or a collection the caller may not read."""

    class _Local:
        async def query_all(self, sql, params=None, **_k):
            insert = (
                "INSERT INTO loom.conversation_threads (org, namespace, agent, thread_id,"
                " title, user_id, created_at, updated_at, tombstoned_at) VALUES"
                f" ('{ORG}', '{STD}', 'bot', 't1', 'old', 'u1', '2026-01-01', '2026-01-01', NULL),"
                f" ('{ORG}', '{STD}', 'bot', 't1', 'Renewal', 'u1', '2026-01-01', '2026-01-02',"
                " NULL),"
                f" ('{ORG}', '{STD}', 'bot', 't2', 'theirs', 'u2', '2026-01-01', '2026-01-01',"
                " NULL),"
                f" ('{ORG}', '{STD}', 'bot', 't3', 'mine', 'u1', '2026-01-01', '2026-01-01', NULL),"
                f" ('{ORG}', '{STD}', 'bot', 't3', 'moved', 'u2', '2026-01-01', '2026-01-02', NULL),"
                f" ('{ORG}', '{STD}', 'bot', 't4', 'gone', 'u1', '2026-01-01', '2026-01-01',"
                " '2026-01-03'),"
                f" ('{ORG}', '{PRIV}', 'bot', 't5', 'restricted', 'u1', '2026-01-01',"
                " '2026-01-01', NULL),"
                f" ('{ORG}', 'col-hidden', 'bot', 't6', 'collection', 'u1', '2026-01-01',"
                " '2026-01-01', NULL)"
            )
            return run([ddl("conversation_threads"), insert], sql, params)

    got = asyncio.run(
        store_exports.export_conversation_threads(
            ORG,
            scope_type,
            scope_value,
            include_tombstoned=include_tombstoned,
            limit=10,
            shown=shown,
            ch=_Local(),
        )
    )
    assert [(r["namespace"], r["thread_id"], r["title"]) for r in got] == expected


def test_a_turn_written_between_the_size_pass_and_the_text_read_is_not_served() -> None:
    """A turn the size pass never measured is dropped, and the measured turn it pushed
    out of the text read's page marks the section truncated."""

    def key(thread: str, second: int, msg: str) -> dict:
        ts = datetime(2026, 1, 1, 0, 0, second)
        return {"namespace": STD, "thread_id": thread, "ts": ts, "msg_id": msg, "row_bytes": 6}

    class _Racing:
        async def query_all(self, sql, params=None, **_k):
            if "bytes_before_previous" in sql:
                return [
                    {**key("t1", 1, "m1"), "bytes_before": 0},
                    {**key("t9", 1, "m9"), "bytes_before": 6},
                ]
            # A turn appended to t1 meanwhile sorts before t9's and takes its place.
            assert params["kept"] == 2
            return [
                {**key("t1", 1, "m1"), "content": "a"},
                {**key("t1", 2, "m-new"), "content": "huge"},
            ]

    got, left_out = asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace",
            STD,
            include_tombstoned=True,
            limit=10,
            max_bytes=100,
            as_of=_AS_OF,
            ch=_Racing(),
        )
    )
    assert [r["msg_id"] for r in got] == ["m1"] and left_out


def test_two_measured_copies_of_one_turn_are_both_served() -> None:
    """A save racing a transcript append can leave two rows of one turn; both were
    measured, so both are served and nothing is reported left out."""
    turn = {
        "namespace": STD,
        "thread_id": "t1",
        "ts": datetime(2026, 1, 1),
        "msg_id": "m1",
        "row_bytes": 6,
    }

    class _Twice:
        async def query_all(self, sql, params=None, **_k):
            if "bytes_before_previous" in sql:
                return [{**turn, "bytes_before": 0}, {**turn, "bytes_before": 6}]
            assert params["kept"] == 2
            return [{**turn, "is_saved": True}, {**turn, "is_saved": False}]

    got, left_out = asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace",
            STD,
            include_tombstoned=True,
            limit=10,
            max_bytes=100,
            as_of=_AS_OF,
            ch=_Twice(),
        )
    )
    assert [r["is_saved"] for r in got] == [True, False] and not left_out
    assert all("row_bytes" not in r for r in got)


def test_the_turns_stop_at_the_row_limit_without_reading_the_next_ones_text() -> None:
    """The size pass reads one row past `limit` to say more exist; the text read asks
    only for the `limit` rows served."""

    def turn(msg: str) -> dict:
        return {
            "namespace": STD,
            "thread_id": "t1",
            "ts": datetime(2026, 1, 1),
            "msg_id": msg,
            "row_bytes": 6,
        }

    class _Full:
        async def query_all(self, sql, params=None, **_k):
            if "bytes_before_previous" in sql:
                assert params["lim"] == 3
                return [{**turn(m), "bytes_before": 0} for m in ("m1", "m2", "m3")]
            assert params["kept"] == 2 and params["last_mid"] == "m2"
            return [turn("m1"), turn("m2")]

    got, left_out = asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace",
            STD,
            include_tombstoned=True,
            limit=2,
            max_bytes=100,
            as_of=_AS_OF,
            ch=_Full(),
        )
    )
    assert [r["msg_id"] for r in got] == ["m1", "m2"] and left_out


def test_an_uncounted_copy_that_ties_on_the_last_key_is_not_served() -> None:
    """Two copies of one turn share its sort key; when the text read returns the copy the
    size pass left out, it is dropped by its size and the section says rows are missing."""
    key = {"namespace": STD, "thread_id": "t1", "ts": datetime(2026, 1, 1), "msg_id": "m1"}

    class _Tie:
        async def query_all(self, sql, params=None, **_k):
            if "bytes_before_previous" in sql:
                return [
                    {**key, "row_bytes": 6, "bytes_before": 0},
                    {**key, "row_bytes": 999, "bytes_before": 6},
                ]
            return [{**key, "row_bytes": 999, "content": "huge"}]

    got, left_out = asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace",
            STD,
            include_tombstoned=True,
            limit=10,
            max_bytes=6,
            as_of=_AS_OF,
            ch=_Tie(),
        )
    )
    assert got == [] and left_out


def test_under_postgres_the_memory_section_reads_the_authoritys_heads(monkeypatch) -> None:
    """Under the Postgres authority the memory section is the heads Postgres holds (a
    committed write ClickHouse has not received is in, a delete it has not received is
    out), filtered by the same scope and visibility before the LIMIT; ClickHouse is not
    read."""
    from server.core import pg

    seen: list[tuple[str, tuple[object, ...]]] = []

    async def _fetch(sql, *args):
        seen.append((sql, args))
        return [
            {
                "org": ORG,
                "namespace": STD,
                "agent": "a",
                "user_id": "u",
                "session_id": "-",
                "memory_id": "00000000-0000-0000-0000-000000000001",
                "memory_key": "k",
                "version": 7,
                "content_key": None,
                "row": {
                    "memory_type": "semantic",
                    "value": '"v"',
                    "confidence": 0.5,
                    "source_trace": "t",
                    "sensitivity": "low",
                    "created_at": "2026-01-02T03:04:05",
                    "expires_at": None,
                    "tombstoned_at": None,
                },
            }
        ]

    async def _no_clickhouse(*_a, **_k):
        raise AssertionError("ClickHouse read under the Postgres authority")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", _fetch)
    monkeypatch.setattr(store_exports, "export_memory", _no_clickhouse)
    shown = Shown(hidden=(PRIV,), collections=("col-a",))
    kept, count, truncated = asyncio.run(
        h._export_memory(ORG, "user_id", "u", include_tombstoned=False, limit=1, shown=shown)
    )
    assert (count, truncated) == (1, False)
    assert kept[0]["value"] == '"v"' and kept[0]["version"] == 7
    assert kept[0]["created_at"] == datetime(2026, 1, 2, 3, 4, 5)
    assert kept[0]["tombstoned_at"] is None
    [(sql, args)] = seen
    assert "FROM loom.memory_current" in sql and "user_id = $2" in sql
    assert "row->>'tombstoned_at' IS NULL" in sql
    assert "namespace !~ '^(acl|crs)-[0-9a-f]{24}$'" in sql  # no mirror or code store is exported
    assert args == (ORG, "u", 2, [PRIV], "col-", ["col-a"])


def test_under_postgres_a_list_exports_the_conversations_and_thread_heads_of_each_name(
    monkeypatch,
) -> None:
    """Under the Postgres authority a namespace list bounds the turns' tombstone and saved
    state joins by its names, as a namespace bounds them, and the thread heads bind the
    names as one array, less a name Postgres cannot store."""
    import json

    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    scope = json.dumps([STD, PRIV, "bad\x00"])
    sent: list[tuple[str, dict]] = []

    class _Recording:
        async def query_all(self, sql, params=None, **_k):
            sent.append((sql, dict(params or {})))
            return []

    asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace_list",
            scope,
            include_tombstoned=False,
            limit=10,
            max_bytes=1000,
            as_of=_AS_OF,
            ch=_Recording(),
        )
    )
    [(sql, params)] = sent
    bound = "org = {org:String} AND namespace IN {scope_names:Array(String)}"
    assert f"FROM loom.conversation_states WHERE {bound}" in " ".join(sql.split())
    # the tombstone join, the saved state join and the turns
    assert sql.count("namespace IN {scope_names:Array(String)}") == 3
    assert params["scope_names"] == [STD, PRIV, "bad\x00"]

    fetched: list[tuple[str, tuple[object, ...]]] = []

    async def _fetch(sql, *args):
        fetched.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", _fetch)
    asyncio.run(
        store_exports.export_conversation_thread_heads(
            ORG, "namespace_list", scope, include_tombstoned=False, limit=10
        )
    )
    [(sql, args)] = fetched
    assert "FROM loom.conversation_threads" in sql and "namespace = ANY($2::text[])" in sql
    assert args[:3] == (ORG, [STD, PRIV], 10)


def test_under_postgres_a_scope_postgres_cannot_store_exports_no_memory(monkeypatch) -> None:
    from server.core import pg

    async def _fetch(*_a):
        raise AssertionError("sent to Postgres")

    monkeypatch.setattr(pg, "fetch", _fetch)
    for scope in ("u\x00", "u\ud800"):
        rows = asyncio.run(
            store_exports.export_memory_heads(
                ORG, "user_id", scope, include_tombstoned=True, limit=5
            )
        )
        assert rows == []
