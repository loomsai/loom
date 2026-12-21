"""The follow engine's subject for vocabulary refs, on a real git history: a pending row
is baselined at the commit it was resolved at; a docstring edit, a comment edit and a
method body edit move the baseline quietly; a method renamed in a referenced class, a
parameter added and a message field retyped read Changed, with the members or the
signatures before and after and the commit of the change; a ref whose code comes back
leaves the stale states with nothing left over; a file ref is never Changed; and rows
printed under other rules are printed again without a flag, while a change behind them
is still found, also when the backlog outlasts a slice."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import anchor_follow, memory_links
from server.code.app.anchor_reads import RepoReads, Turnover
from server.code.domain.declaration import fingerprint_version
from server.code.domain.symbol_prints import PRINTS_VERSION
from server.identity.app import ontology_refs_follow as follow
from server.identity.app import ontology_refs_pass as refs_pass
from server.identity.app.code_refs import ResolvedRef
from server.identity.app.ontology_refs import pending_row
from server.identity.app.ontology_refs_follow import OntologyRefs, settle_owed
from server.identity.app.ontology_refs_pass import RefsResult
from server.identity.store import ontology_refs as store
from server.identity.store.ontology_refs import ref_row
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock
from tests.unit.git_repo import git
from tests.unit.ontology_refs_fake import CNS, NS, ORG, RID, T0, RefsTable

ACCOUNT = '''class Account:
    """A billing account."""

    def close(self):
        return self.balance == 0

    def open(self, owner):
        self.owner = owner
        return True
'''
CUSTOMER_PROTO = """syntax = "proto3";

message Customer {
  // the customer's id
  int64 id = 1;
  string name = 2;
}
"""


class _State:
    """loom.code_index_state as a dict: the cursors and the checked head."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str, str], str] = {}

    async def get_state(self, org: str, namespace: str, key: str) -> str:
        return self.values.get((org, namespace, key), "")

    async def set_state(self, org: str, namespace: str, key: str, value: str) -> None:
        self.values[org, namespace, key] = value


class _Repo:
    """The repository of CNS, one commit per `commit`."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        git(root, "init", "-q", "-b", "main")
        cfg = SimpleNamespace(git_dir=str(root / ".git"))
        monkeypatch.setattr(memory_links, "repo_for_namespace", lambda org, ns: cfg)

    def commit(self, files: dict[str, str | None]) -> str:
        for name, text in files.items():
            if text is None:
                git(self.root, "rm", "-q", name)
                continue
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "c")
        return git(self.root, "rev-parse", "HEAD").strip()


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> RefsTable:
    return RefsTable(monkeypatch)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Repo:
    """A git repository, an empty index and mirror search, and the index's declaration
    head of a definition: its first line at the newest commit."""
    monkeypatch.setattr(memory_links, "CodeRepo", lambda *_: _State())
    made = _Repo(tmp_path, monkeypatch)

    async def no_candidates(org: str, cns: str, **_: Any) -> list[Any]:
        return []

    async def containing(self: RepoReads, base: str, head: str, literal: str, *, limit: int) -> Any:
        return []

    async def turnover(self: RepoReads, base: str, head: str, *, limit: int) -> Turnover:
        return Turnover([], [], [])

    async def indexed(org: str, cns: str, path: str, *, names: Any, qualified_names: Any) -> Any:
        head = git(made.root, "rev-parse", "HEAD").strip()
        file = await memory_links.parsed(org, cns, head, path)
        found = [d for d in file.defs if d.qualified_name in qualified_names] if file else []
        return [(d, file.lines[d.start_line - 1].strip()) for d in found if file]

    monkeypatch.setattr(memory_links, "candidates", no_candidates)
    monkeypatch.setattr(memory_links, "indexed_file_definitions", indexed)
    monkeypatch.setattr(RepoReads, "containing", containing)
    monkeypatch.setattr(RepoReads, "turnover", turnover)
    return made


def _files() -> RepoReads:
    return RepoReads(ORG, CNS, limits=follow.MIRROR_LIMITS, label="vocabulary refs")


async def _qualified(commit: str, path: str, name: str) -> str:
    file = await memory_links.parsed(ORG, CNS, commit, path)
    assert file is not None
    (found,) = [d for d in file.defs if d.name == name]
    return found.qualified_name


async def _baselined(
    table: RefsTable,
    commit: str,
    path: str,
    name: str = "",
    *,
    kind: str,
    def_kind: str,
    term: str = "customer",
) -> dict[str, Any]:
    """A register's pending row of a ref resolved at `commit`, baselined there."""
    qualified = await _qualified(commit, path, name) if name else ""
    declared = f"{RID}:{path}#{name}" if name else f"{RID}:{path}"
    resolved = ResolvedRef(
        declared, "", RID, "acme/billing", CNS, path, qualified, kind, def_kind, commit, "", False
    )
    table.put(
        pending_row(resolved, org=ORG, namespace=NS, kind="entity_type", name=term, actor="a")
    )
    assert await settle_owed(OntologyRefs(ORG, CNS, commit, _files(), RefsResult()), until=math.inf)
    return next(r for r in table.live() if (r["declared"], r["name"]) == (declared, term))


async def _followed(table: RefsTable, checked: str, head: str) -> tuple[dict[str, Any], RefsResult]:
    """The one live row once the follow went from `checked` to `head`."""
    result = RefsResult()
    files = _files()
    subject = OntologyRefs(ORG, CNS, head, files, result)
    assert await anchor_follow.follow_to(subject, ORG, CNS, checked, head, files, result)
    (row,) = table.live()
    return row, result


async def test_ready_leaves_out_pending_rows_and_rows_checked_past_the_head(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    c1 = repo.commit({"a.py": ACCOUNT.replace("return True", "return 1")})
    subject = OntologyRefs(ORG, CNS, c0, _files(), RefsResult())
    base = ref_row(org=ORG, code_namespace=CNS, namespace=NS, kind="entity_type", name="customer")
    pending = ref_row(base, path="p.py", fingerprint_version="")
    ahead = ref_row(base, path="q.py", fingerprint_version="1", checked_commit=c1)
    foreign = ref_row(base, path="r.py", fingerprint_version="older", checked_commit=c0)
    assert await subject._ready([pending, ahead, foreign]) == [foreign]


async def test_a_pending_row_is_baselined_where_it_was_resolved_and_caught_up_to_head(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(self)", "def close(self, now)")})
    defined = (await memory_links.parsed(ORG, CNS, c0, "a.py")).defs  # type: ignore[union-attr]
    (close,) = [d for d in defined if d.name == "close"]
    result = RefsResult()
    table.put(
        pending_row(
            ResolvedRef(
                f"{RID}:a.py#Account.close", "", RID, "acme/billing", CNS, "a.py",
                close.qualified_name, "function", "leaf", c0, "def close(self):", False,
            ),
            org=ORG, namespace=NS, kind="entity_type", name="customer", actor="a",
        )
    )  # fmt: skip
    files = _files()
    subject = OntologyRefs(ORG, CNS, c1, files, result)
    assert await settle_owed(subject, until=math.inf)
    (row,) = table.live()
    assert (row["state"], row["shown_state"], row["checked_commit"], row["covered"]) == (
        "fresh",
        "current",
        c0,
        0,
    )
    assert (row["fingerprint_version"], row["prints_version"]) == (
        fingerprint_version(),
        PRINTS_VERSION,
    )
    assert (row["body_hash"], row["sig_hash"]) == (close.body_hash, close.sig_hash)
    assert row["baseline_signature"] == "def close(self):"
    assert result.baselined == 1
    # the catch-up rechecks it from its baseline: a change before the first pass is found
    await anchor_follow.catch_up(subject, ORG, CNS, c1, files, result, batch=10)
    (row,) = table.live()
    assert (row["shown_state"], row["change_kind"], row["last_change_commit"]) == (
        "changed",
        "signature",
        c1,
    )
    assert row["checked_signature"] == "def close(self, now):"


async def test_a_pending_row_whose_commit_left_the_mirror_is_baselined_at_head(
    table: RefsTable, repo: _Repo
) -> None:
    head = repo.commit({"a.py": ACCOUNT})
    qualified = await _qualified(head, "a.py", "Account")
    gone = "f" * 40
    table.put(
        pending_row(
            ResolvedRef(
                f"{RID}:a.py#Account", "", RID, "acme/billing", CNS, "a.py", qualified,
                "class", "container", gone, "", False,
            ),
            org=ORG, namespace=NS, kind="entity_type", name="customer", actor="a",
        )
    )  # fmt: skip
    result = RefsResult()
    assert await settle_owed(OntologyRefs(ORG, CNS, head, _files(), result), until=math.inf)
    (row,) = table.live()
    assert (row["checked_commit"], row["shown_state"], result.baselined_at_head) == (
        head,
        "current",
        1,
    )
    assert result.errors and "taken at the pass head" in result.errors[0]


async def test_a_method_body_or_docstring_edit_in_a_referenced_class_is_quiet(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": ACCOUNT.replace("return True", "return bool(owner)")})
    row, result = await _followed(table, c0, c1)
    assert (row["state"], row["shown_state"], row["change_kind"]) == ("fresh", "current", "")
    assert (row["last_change_commit"], row["members_before"], result.quiet) == ("", [], 1)
    # the baseline is the edited text now: the next change is read against it
    assert (row["body_hash"], row["baseline_commit"]) == (row["checked_hash"], c1)
    c2 = repo.commit(
        {"a.py": ACCOUNT.replace("return True", "return bool(owner)").replace("A billing", "One")}
    )
    row, result = await _followed(table, c1, c2)
    assert (row["shown_state"], result.quiet) == ("current", 1)


async def test_a_method_renamed_in_a_referenced_class_reads_changed_with_its_members(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(", "def close_account(")})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"], row["last_change_commit"]) == (
        "changed",
        "members",
        c1,
    )
    assert row["sig_hash"] == row["checked_sig_hash"]
    assert row["members_sig_hash"] != row["checked_members_sig_hash"]
    assert "def close(self):" in row["members_before"]
    assert "def close_account(self):" in row["members_now"]
    assert result.flagged == 1
    # a later edit of a method body leaves the flag and the members it was read against
    c2 = repo.commit(
        {"a.py": ACCOUNT.replace("def close(", "def close_account(").replace("True", "1")}
    )
    again, _ = await _followed(table, c1, c2)
    assert (again["shown_state"], again["members_before"]) == ("changed", row["members_before"])
    # the code back as it was accepted: no longer stale, nothing left of the change
    c3 = repo.commit({"a.py": ACCOUNT})
    back, _ = await _followed(table, c2, c3)
    assert (back["shown_state"], back["change_kind"], back["last_change_commit"]) == (
        "current",
        "",
        "",
    )
    assert (back["members_before"], back["members_now"]) == ([], [])


async def test_a_parameter_added_reads_a_signature_change_with_both_heads(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "close", kind="function", def_kind="leaf")
    table.put(ref_row(table.live()[0], baseline_signature="def close(self):"))
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(self)", "def close(self, now)")})
    row, _ = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"], row["last_change_commit"]) == (
        "changed",
        "signature",
        c1,
    )
    assert (row["baseline_signature"], row["checked_signature"]) == (
        "def close(self):",
        "def close(self, now):",
    )
    assert (row["members_before"], row["members_now"]) == ([], [])


async def test_a_function_body_edit_is_quiet(table: RefsTable, repo: _Repo) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "close", kind="function", def_kind="leaf")
    c1 = repo.commit({"a.py": ACCOUNT.replace("self.balance == 0", "not self.balance")})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], row["last_change_commit"], result.quiet) == ("current", "", 1)


async def test_a_message_without_a_grammar_reads_its_fields_and_ignores_comments(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"c.proto": CUSTOMER_PROTO})
    await _baselined(table, c0, "c.proto", "Customer", kind="struct", def_kind="container")
    c1 = repo.commit({"c.proto": CUSTOMER_PROTO.replace("the customer's id", "its id")})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], result.quiet) == ("current", 1)
    c2 = repo.commit(
        {
            "c.proto": CUSTOMER_PROTO.replace("the customer's id", "its id").replace(
                "int64", "string"
            )
        }
    )
    row, _ = await _followed(table, c1, c2)
    assert (row["shown_state"], row["change_kind"], row["last_change_commit"]) == (
        "changed",
        "members",
        c2,
    )
    assert "int64 id = 1;" in row["members_before"]
    assert "string id = 1;" in row["members_now"]


async def test_a_class_moved_to_another_file_reads_current_at_its_new_path(
    table: RefsTable, repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def containing(self: RepoReads, base: str, head: str, literal: str, *, limit: int) -> Any:
        # the mirror's grep: the files the range added or changed that hold the word
        changed = git(repo.root, "diff", "--name-only", base, head).split()
        return [p for p in changed if literal in git(repo.root, "show", f"{head}:{p}")]

    monkeypatch.setattr(RepoReads, "containing", containing)
    rest = "TAX = 1\n"
    c0 = repo.commit({"a.py": ACCOUNT + "\n\n" + rest})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": rest, "b.py": ACCOUNT})
    moved, result = await _followed(table, c0, c1)
    assert (moved["path"], moved["state"], moved["shown_state"]) == ("b.py", "moved", "current")
    assert moved["qualified_name"] == await _qualified(c1, "b.py", "Account")
    assert (moved["declared"], moved["last_change_commit"], result.flagged) == (
        row["declared"],
        "",
        0,
    )


async def test_a_file_ref_never_reads_changed_and_reads_missing_once_removed(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT, "b.py": "X = 1\n"})
    row = await _baselined(table, c0, "a.py", kind="", def_kind="file")
    assert (row["def_kind"], row["body_hash"], row["shown_state"]) == ("file", "file", "current")
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(self)", "def close(self, now)")})
    result = RefsResult()
    files = _files()
    subject = OntologyRefs(ORG, CNS, c1, files, result)
    assert await anchor_follow.follow_to(subject, ORG, CNS, c0, c1, files, result)
    (row,) = table.live()
    assert row["shown_state"] == "current"
    c2 = repo.commit({"a.py": None})
    row, _ = await _followed(table, c1, c2)
    assert (row["shown_state"], row["last_change_commit"]) == ("missing", c2)


async def test_write_covered_keeps_the_time_a_lost_row_was_lost_at(
    table: RefsTable, repo: _Repo
) -> None:
    head = repo.commit({"a.py": ACCOUNT})
    then = "c" * 40
    base = ref_row(org=ORG, code_namespace=CNS, namespace=NS, kind="entity_type",
                   name="customer", fingerprint_version="1", checked_commit=then, checked_at=T0)  # fmt: skip
    lost = ref_row(base, path="gone.py", state="missing", shown_state="missing")
    fresh = ref_row(base, path="a.py", state="fresh", shown_state="current")
    table.put(lost, fresh)
    subject = OntologyRefs(ORG, CNS, head, _files(), RefsResult())
    await subject.write_covered(ORG, CNS, [lost, fresh], head)
    by_path = {r["path"]: r for r in table.live()}
    assert (by_path["gone.py"]["checked_at"], by_path["gone.py"]["checked_commit"]) == (T0, then)
    assert by_path["a.py"]["checked_at"] > T0
    assert by_path["a.py"]["checked_commit"] == head
    assert {r["covered"] for r in table.live()} == {1}


async def test_a_prints_version_bump_rehashes_without_a_flag(table: RefsTable, repo: _Repo) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": ACCOUNT.replace("return True", "return 1")})
    row, _ = await _followed(table, c0, c1)
    table.put(ref_row(row, prints_version=0, members_sig_hash="", checked_members_sig_hash=""))
    result = RefsResult()
    assert await settle_owed(OntologyRefs(ORG, CNS, c1, _files(), result), until=math.inf)
    (now,) = table.live()
    assert (now["shown_state"], now["prints_version"], now["checked_commit"]) == (
        "current",
        PRINTS_VERSION,
        c1,
    )
    assert now["members_sig_hash"] == now["checked_members_sig_hash"] != ""
    assert (result.rehashed, result.flagged) == (1, 0)


def _baseline_prints(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(row[k] for k in ("sig_hash", "doc_blind_hash", "own_hash", "members_sig_hash"))


async def _printed_at(commit: str, path: str, name: str, def_kind: str) -> tuple[str, ...]:
    """The prints of `name` at `commit` under this build's rules, as the follow takes them."""
    subject = OntologyRefs(ORG, CNS, commit, _files(), RefsResult())
    prints = await subject._prints_at(commit, path, name, def_kind)
    assert prints is not None
    return (prints.sig, prints.doc_blind, prints.own, prints.members_sig)


async def test_a_move_keeps_the_baseline_it_printed_again_under_this_builds_rules(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    # printed under older rules, which had no members print
    table.put(ref_row(row, prints_version=0, members_sig_hash="", checked_members_sig_hash=""))
    # the class moves down its file unchanged: the follow meets it as a move, before any
    # settle of owed rows prints it again
    c1 = repo.commit({"a.py": "X = 1\n\n\n" + ACCOUNT})
    moved, _ = await _followed(table, c0, c1)
    assert moved["start_line"] != row["start_line"]
    assert moved["prints_version"] == PRINTS_VERSION
    expected = await _printed_at(c0, "a.py", row["qualified_name"], "container")
    assert _baseline_prints(moved) == expected
    assert moved["members_sig_hash"] != ""
    # a method body edit after it is read against that baseline: quiet
    c2 = repo.commit({"a.py": "X = 1\n\n\n" + ACCOUNT.replace("return True", "return 1")})
    edited, result = await _followed(table, c1, c2)
    assert (edited["shown_state"], result.quiet, result.flagged) == ("current", 1, 0)


async def test_a_change_keeps_the_baseline_it_printed_again_under_this_builds_rules(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    table.put(ref_row(row, prints_version=0, members_sig_hash="", checked_members_sig_hash=""))
    c1 = repo.commit({"a.py": ACCOUNT.replace("class Account:", "class Account(Base):")})
    changed, _ = await _followed(table, c0, c1)
    assert (changed["shown_state"], changed["change_kind"]) == ("changed", "signature")
    assert changed["prints_version"] == PRINTS_VERSION
    expected = await _printed_at(c0, "a.py", row["qualified_name"], "container")
    assert _baseline_prints(changed) == expected


async def test_a_raced_move_writes_nothing_over_the_newer_version(
    table: RefsTable, repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "close", kind="function", def_kind="leaf")
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(self)", "def close(self, now)")})
    result = RefsResult()
    files = _files()
    subject = OntologyRefs(ORG, CNS, c1, files, result)
    current = subject.current
    kept: list[Any] = []

    async def raced(org: str, moves: Any) -> Any:
        # a confirm lands between the follow's read and its write
        (read,) = table.live()
        table.put(ref_row(read, confirmed_by="admin@x", confirmed_note="still holds"))
        kept.extend(await current(org, moves))
        return kept

    monkeypatch.setattr(subject, "current", raced)
    assert await anchor_follow.follow_to(subject, ORG, CNS, c0, c1, files, result)
    (row,) = table.live()
    assert kept == []
    assert (row["confirmed_by"], row["shown_state"], row["checked_commit"]) == (
        "admin@x",
        "current",
        c0,
    )


async def test_a_rehash_that_lands_changed_takes_its_checked_commit(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "close", kind="function", def_kind="leaf")
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(self)", "def close(self, now)")})
    (row,) = table.live()
    # checked at c1 under older rules that took the change for a quiet one
    table.put(ref_row(row, checked_commit=c1, fingerprint_version="older", prints_version=0))
    assert await settle_owed(OntologyRefs(ORG, CNS, c1, _files(), RefsResult()), until=math.inf)
    (now,) = table.live()
    assert (now["shown_state"], now["change_kind"], now["last_change_commit"]) == (
        "changed",
        "signature",
        c1,
    )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    for module in (anchor_follow, follow, refs_pass):
        monkeypatch.setattr(module, "time", seam)
    return clock


async def test_a_backlog_longer_than_a_slice_still_flags_a_late_change(
    table: RefsTable, repo: _Repo, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT, "b.py": ACCOUNT.replace("Account", "Ledger")})
    for path, name in (("a.py", "Account"), ("b.py", "Ledger")):
        await _baselined(table, c0, path, name, kind="class", def_kind="container", term=name)
    await memory_links.set_checked_head(ORG, CNS, c0, mark=follow.CHECKED_MARK)
    # a fingerprint bump: every row is owed, and one page settles per slice
    table.inserted = [r | {"fingerprint_version": "older"} for r in table.inserted]
    monkeypatch.setattr(follow, "BASELINE_PAGE", 1)
    owed = store.owed

    async def slow_owed(*args: Any, **kw: Any) -> Any:
        clock.advance(refs_pass.REPO_SLICE_S)  # a page takes the whole slice
        return await owed(*args, **kw)

    monkeypatch.setattr(store, "owed", slow_owed)
    # the change lands on the row the first slice does not reach
    c1 = repo.commit(
        {"b.py": ACCOUNT.replace("Account", "Ledger").replace("def close(", "def shut(")}
    )
    results = []
    for _ in range(4):
        result = RefsResult()
        files = _files()
        subject = OntologyRefs(ORG, CNS, c1, files, result)
        left = await refs_pass._slice(
            subject, ORG, CNS, c1, files, result, clock.monotonic() + refs_pass.REPO_SLICE_S
        )
        results.append(left)
        clock.advance(refs_pass.REPO_YIELD_S)
    assert results[0] is True  # the backlog went on past the first slice
    by_path = {r["path"]: r for r in table.live()}
    assert {r["fingerprint_version"] for r in by_path.values()} == {fingerprint_version()}
    assert (by_path["b.py"]["shown_state"], by_path["b.py"]["last_change_commit"]) == (
        "changed",
        c1,
    )
    assert by_path["a.py"]["shown_state"] == "current"


async def test_the_lost_window_counts_from_state_since_and_pending_rows_are_never_uncovered() -> (
    None
):
    ch = RecordingCH().on("FROM loom.ontology_code_refs", [])
    await store.lost(ORG, CNS, days=30, ch=ch)  # type: ignore[arg-type]
    await store.uncovered(ORG, CNS, "h", after=None, limit=10, ch=ch)  # type: ignore[arg-type]
    lost, uncovered = (
        s.sql.split(" WHERE ", 1)[1] for s in ch.statements("FROM loom.ontology_code_refs")
    )
    assert "state_since >= now64(3) - toIntervalDay" in lost and "checked_at" not in lost
    assert "state != 'pending'" in uncovered and "fingerprint_version != ''" in uncovered
