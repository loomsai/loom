"""A vocabulary entry's code refs followed on a repository indexed in this process: a
register writes the rows and the follow baselines them; a signature change flags the
entry Changed, which the worklist lists and an admin confirms at the commit they read; a
body edit stays quiet; a rename reads Renamed, a removed file Missing; a retire and a
restore keep the flag; and the repository's removal, whose erasure saga deletes the rows
of its code namespace, the copied code text with them."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import shutil
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._indexed_repo import Repo, index_commit  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("drift")
CUSTOMER_PY = """class Customer:
    def save(self, force: bool = False):
        return force

    def load(self):
        return None
"""


@dataclasses.dataclass
class _Repo:
    repo: Repo
    trunk: str  # the repository's trunk code namespace
    name: str  # owner/name
    ns: str  # the vocabulary's namespace

    async def commit(self, files: dict[str, str | None]) -> str:
        sha = self.repo.commit(files)
        await index_commit(ORG, self.trunk, self.repo, sha, list(files))
        return sha

    async def follow(self) -> Any:
        """One slice of the refs follow on the trunk, as `code.refresh` runs it."""
        from server.identity.app import ontology_refs_pass

        result = await ontology_refs_pass.follow_repository(ORG, self.trunk)
        assert result is not None
        assert not result.errors, result.errors
        return result


@pytest.fixture
async def indexed(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Repo]:
    """acme/shop-<tag> registered at its trunk with `models/customer.py` indexed."""
    from server.auth import machines
    from server.code.app.index import repo_registry
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    await get_client().connect()
    tag = uuid.uuid4().hex[:6]
    name = f"acme/shop-{tag}"
    repo = Repo(tmp_path / "shop")
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-shop-{tag}",
        repo=name,
        git_dir=str(repo.root / ".git"),
        git_remote=f"https://github.com/acme/shop-{tag}.git",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "ontology_code_refs_enabled", True)

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    async def fleet_at_cached(_migration: int) -> bool:
        return True

    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    # The fleet gates are the unit tests'; this process is no replica of a fleet.
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
    env = _Repo(repo, cfg.namespace, name, f"vocab-{tag}")
    await env.commit({"models/customer.py": CUSTOMER_PY})
    try:
        yield env
    finally:
        set_registry_repos([], frozenset())


@contextlib.contextmanager
def _admin(*namespaces: str) -> Iterator[None]:
    """In-process calls in this block act as a person's admin token on `namespaces`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="it@example.com",
            org=ORG,
            namespaces=namespaces,
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def _register(env: _Repo, refs: list[str], **fields: Any) -> Any:
    from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_register_ontology

    with _admin(env.ns, env.trunk):
        return await handle_namespace_register_ontology(
            NamespaceRegisterOntologyInput(
                org=ORG,
                namespace=env.ns,
                kind="entity_type",
                name="customer",
                code_refs=[f"{env.name}:{r}" for r in refs],
                **fields,
            )
        )


async def _entry(env: _Repo) -> Any:
    from server.identity.api.models_namespace_catalog import NamespaceListOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_list_ontology

    with _admin(env.ns, env.trunk):
        out = await handle_namespace_list_ontology(
            NamespaceListOntologyInput(org=ORG, namespace=env.ns, names=["customer"], status=None)
        )
    [entry] = out.entries
    return entry


async def _confirm(env: _Repo, *seen: str, note: str = "") -> Any:
    from server.identity.api.models_ontology_confirm import NamespaceConfirmOntologyInput
    from server.identity.app.namespace_ontology_confirm import handle_namespace_confirm_ontology

    with _admin(env.ns, env.trunk):
        return await handle_namespace_confirm_ontology(
            NamespaceConfirmOntologyInput(
                org=ORG,
                namespace=env.ns,
                kind="entity_type",
                name="customer",
                seen_commits=list(seen),
                note=note,
            )
        )


async def test_a_signature_change_is_flagged_listed_and_confirmed(indexed: _Repo) -> None:
    from server.core.errors import PreconditionFailedError
    from server.identity.app.ontology_worklist import stale_terms

    out = await _register(indexed, ["models/customer.py#Customer.save"])
    assert [r.state for r in out.entry.refs] == ["pending"]
    await indexed.follow()
    [ref] = (await _entry(indexed)).refs
    assert (ref.state, ref.commit) == ("current", "")
    sha = await indexed.commit(
        {"models/customer.py": CUSTOMER_PY.replace("force: bool = False", "force: bool, dry: bool")}
    )
    await indexed.follow()
    entry = await _entry(indexed)
    [ref] = entry.refs
    assert (ref.state, ref.change, ref.commit) == ("changed", "signature", sha)
    assert "force: bool = False" in ref.signature_before
    assert "dry: bool" in ref.signature_now
    assert entry.possibly_stale and not entry.stale_hidden
    total, capped, [listed] = await stale_terms(ORG, indexed.ns, 10, None)  # type: ignore[arg-type]
    assert (total, capped) == (1, False)
    assert (listed.target_key, listed.state, listed.label) == (
        "entity_type/customer",
        "changed",
        "customer",
    )

    with pytest.raises(PreconditionFailedError) as unseen:
        await _confirm(indexed, "0" * 12)
    assert unseen.value.extra["reason"] == "ontology_changed_since_seen"
    assert unseen.value.extra["unseen"] == [
        {"ref": f"{indexed.name}:models/customer.py#Customer.save", "commit": sha}
    ]
    done = await _confirm(indexed, sha[:12], note="still the paying account")
    assert (done.confirmed, done.commits, done.cleared) == (True, [sha], 1)
    [ref] = done.refs
    assert (ref.state, ref.confirmed_by, ref.confirmed_note) == (
        "current",
        "it@example.com",
        "still the paying account",
    )
    assert not (await _entry(indexed)).possibly_stale
    assert (await stale_terms(ORG, indexed.ns, 10, None))[0] == 0  # type: ignore[arg-type]
    again = await _confirm(indexed, sha[:12])
    assert (again.confirmed, again.cleared) == (False, 0)
    # The confirmed baseline holds: the next check finds nothing new.
    await indexed.follow()
    assert [r.state for r in (await _entry(indexed)).refs] == ["current"]


async def test_doc_and_body_edits_are_quiet_and_a_rename_reads_renamed(indexed: _Repo) -> None:
    await _register(indexed, ["models/customer.py#Customer.save"])
    await indexed.follow()
    documented = CUSTOMER_PY.replace(
        "        return force", '        """Write it."""\n        # always\n        return force'
    )
    await indexed.commit({"models/customer.py": documented})
    await indexed.follow()
    assert [r.state for r in (await _entry(indexed)).refs] == ["current"]
    edited = documented.replace("return force", "return not force")
    await indexed.commit({"models/customer.py": edited})
    await indexed.follow()
    assert [r.state for r in (await _entry(indexed)).refs] == ["current"]
    # a small definition is followed under a kin name only (code.domain.successor)
    sha = await indexed.commit({"models/customer.py": edited.replace("save", "save_all")})
    await indexed.follow()
    [ref] = (await _entry(indexed)).refs
    assert (ref.state, ref.commit) == ("renamed", sha)
    assert ref.now == f"{indexed.name}:models/customer.py#models.customer::Customer::save_all"
    # an edit that keeps the ref keeps the row the follow moved
    out = await _register(
        indexed, ["models/customer.py#Customer.save"], usage_notes="Saves are idempotent."
    )
    [kept] = out.entry.refs
    assert (kept.state, kept.now, kept.commit) == ("renamed", ref.now, sha)


async def test_a_removed_file_reads_missing_and_refuses_the_confirm(indexed: _Repo) -> None:
    from server.core.errors import PreconditionFailedError

    await _register(indexed, ["models/customer.py"])
    await indexed.follow()
    assert [r.state for r in (await _entry(indexed)).refs] == ["current"]
    sha = await indexed.commit({"models/customer.py": None})
    await indexed.follow()
    [ref] = (await _entry(indexed)).refs
    assert (ref.state, ref.commit) == ("missing", sha)
    with pytest.raises(PreconditionFailedError) as missing:
        await _confirm(indexed, sha[:12])
    assert missing.value.extra["reason"] == "ontology_ref_missing"
    assert "--remove-code-ref" in missing.value.message


async def test_a_retire_and_a_restore_keep_the_flag(indexed: _Repo) -> None:
    await _register(indexed, ["models/customer.py#Customer.save"])
    await indexed.follow()
    sha = await indexed.commit(
        {"models/customer.py": CUSTOMER_PY.replace("force: bool = False", "force: int = 0")}
    )
    await indexed.follow()
    await _register(indexed, ["models/customer.py#Customer.save"], status="tombstoned")
    retired = await _entry(indexed)
    assert (retired.refs, retired.possibly_stale) == ([], False)
    await _register(indexed, ["models/customer.py#Customer.save"])
    [ref] = (await _entry(indexed)).refs
    assert (ref.state, ref.commit) == ("changed", sha)


async def test_a_change_made_while_retired_is_flagged_after_the_restore(indexed: _Repo) -> None:
    await _register(indexed, ["models/customer.py#Customer.save"])
    await indexed.follow()
    await _register(indexed, ["models/customer.py#Customer.save"], status="tombstoned")
    sha = await indexed.commit(
        {"models/customer.py": CUSTOMER_PY.replace("force: bool = False", "force: int = 0")}
    )
    from server.identity.app import ontology_refs_pass

    # a retired entry's refs are not followed: the repository holds no live row
    assert await ontology_refs_pass.follow_repository(ORG, indexed.trunk) is None
    await _register(indexed, ["models/customer.py#Customer.save"])
    await indexed.follow()  # the restored row is rechecked from its checked commit
    [ref] = (await _entry(indexed)).refs
    assert (ref.state, ref.change, ref.commit) == ("changed", "signature", sha)


async def test_the_two_step_reads_answer_what_a_final_read_answers(
    indexed: _Repo, ch_client: Any
) -> None:
    from server.identity.store import ontology_refs as store

    await _register(indexed, ["models/customer.py#Customer.save", "models/customer.py"])
    await indexed.follow()
    await indexed.commit(
        {"models/customer.py": CUSTOMER_PY.replace("force: bool = False", "force: str")}
    )
    await indexed.follow()
    rows = await store.for_namespace(ORG, indexed.ns)
    final = ch_client.query(
        "SELECT ref_key, shown_state, version FROM loom.ontology_code_refs FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL "
        "ORDER BY ref_key",
        parameters={"org": ORG, "ns": indexed.ns},
    ).result_rows
    assert sorted((r["ref_key"], r["shown_state"], r["version"]) for r in rows) == [
        tuple(r) for r in final
    ]
    stale = await store.stale_rows(ORG, indexed.ns)
    assert [r["shown_state"] for r in stale] == ["changed"]


async def test_a_retired_repository_leaves_no_code_text(indexed: _Repo, ch_client: Any) -> None:
    from server.code.api.models_repos import CodeRepoRemoveInput
    from server.code.app import repo_admin
    from server.code.domain.index.repos import set_registry_repos
    from server.erasure.store import ledger

    await _register(indexed, ["models/customer.py#Customer.save"])
    await indexed.follow()

    def count() -> int:
        result = ch_client.query(
            "SELECT count() FROM loom.ontology_code_refs WHERE org = {org:String} "
            "AND code_namespace = {cns:String}",
            parameters={"org": ORG, "cns": indexed.trunk},
        )
        return int(result.result_rows[0][0])

    assert count() > 0
    # the maintainer's removal, which starts the erasure saga of the code namespace
    remove = CodeRepoRemoveInput(org=ORG, namespace=indexed.trunk, confirm=indexed.trunk)
    with _admin(indexed.ns, indexed.trunk):
        out = await repo_admin.handle_code_repo_remove(remove)
    status: dict[str, Any] | None = None
    for _ in range(600):
        status = await ledger.fetch_request_status(out.erasure_id)
        if status is not None and status["status"] in ("completed", "failed"):
            break
        await asyncio.sleep(0.1)
    assert status is not None and status["status"] == "completed", status
    assert count() == 0
    census = json.loads(status["census"])
    assert census["loom.ontology_code_refs"] == 0
    assert "loom.ontology_code_refs" not in json.loads(status["residue"] or "{}")
    # the repository is gone from the configuration: the entry keeps its ref, hidden
    set_registry_repos([], frozenset())
    entry = await _entry(indexed)
    assert (entry.code_refs, entry.code_refs_hidden, entry.refs) == ([], 1, [])
