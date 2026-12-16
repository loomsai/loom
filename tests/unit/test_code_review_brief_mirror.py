"""A review brief for a PR the ledger never saw. The merge commit is the one the read or
the stored row names, else the mirror's first-parent merge for the PR number (one
bounded grep per PR, cached), the title from the tracker record or the merge commit, the
files from the merge's diff; the brief says `source: built_from_mirror`, `ledger:
absent`; the on-demand store is the caller's `store` flag and never a measurement
consumer's. A ledger-backed build is byte-identical to the base brief."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

import server.code.app.review_brief as h
from server.code.api.models_review import CodeReviewBriefInput, CodeReviewBriefOutput
from server.code.app.index import commit_coverage, review_brief_build, review_brief_sources
from server.code.app.index import review_brief as rb
from server.code.app.symbol.dispatch import PROBE_ERROR_TTL_S
from server.code.app.symbol.impact import STAGE_READ_TTL_S
from server.code.domain.extract.extractor_stamp import extractor_stamp, stage_stamps
from server.core.errors import OverloadedError, caller_text
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.test_code_review_brief_sections import (
    DIFF,
    NS,
    ORG,
    PARENT,
    SHA,
    _Calls,
    _fixed_now,
    _Repo,
    _tracker_not_bound,
)

pytestmark = pytest.mark.usefixtures("mirror_here")

MIRROR_SHA = "05c3edcab4349bcf1ff155e32ac74dc321edea0c"


# ---- pure: the merge commit's title -----------------------------------------


def test_merge_title_reads_the_body_for_a_merge_subject_and_the_subject_for_a_squash() -> None:
    assert (
        review_brief_sources.merge_title(
            "Merge pull request #74989 from ClickHouse/fix-ssh", "\nFix SSH exit codes\n\nmore"
        )
        == "Fix SSH exit codes"
    )
    assert (
        review_brief_sources.merge_title("Fix wrong ILIKE results (#117354)", "body")
        == "Fix wrong ILIKE results (#117354)"
    )
    assert (
        review_brief_sources.merge_title("Merge pull request #1 from a/b", "")
        == "Merge pull request #1 from a/b"
    )
    assert review_brief_sources.merge_title("", "") == ""


def test_log_records_parse_the_nul_and_rs_separated_format() -> None:
    text = f"{MIRROR_SHA}\x00Merge pull request #74989 from ClickHouse/fix-ssh\x00Fix SSH\n\x1e\n{SHA}\x00Title (#5)\x00\x1e\n"
    recs = review_brief_sources.parse_log_records(text)
    assert [(s, subj) for s, subj, _ in recs] == [
        (MIRROR_SHA, "Merge pull request #74989 from ClickHouse/fix-ssh"),
        (SHA, "Title (#5)"),
    ]
    assert recs[0][2].startswith("Fix SSH")
    assert (
        review_brief_sources.parse_log_records("") == []
        and review_brief_sources.parse_log_records("garbage\x00x") == []
    )


# ---- the mirror: a real bare repository -------------------------------------


def _git(cwd: Path, *args: str) -> str:
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": "/usr/bin:/bin",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, text=True, capture_output=True
    ).stdout


@pytest.fixture
def mirror(tmp_path: Path) -> tuple[str, str]:
    """A work tree whose master has two PR merges (#7 with a body title, #77
    squashed) and a merge whose BODY cites `(#7)`, then a bare mirror of it.
    Returns (git_dir, merge sha of #7)."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "master")
    (wt / "a.txt").write_text("a\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "init")
    _git(wt, "checkout", "-q", "-b", "fix-7")
    (wt / "src").mkdir()
    (wt / "src" / "f.cpp").write_text("int f() { return 7; }\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "work")
    _git(wt, "checkout", "-q", "master")
    _git(
        wt,
        "merge",
        "-q",
        "--no-ff",
        "fix-7",
        "-m",
        "Merge pull request #7 from org/fix-7\n\nFix the seventh thing\n",
    )
    sha7 = _git(wt, "rev-parse", "HEAD").strip()
    (wt / "b.txt").write_text("b\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "Seventy-seven (#77)")
    _git(wt, "checkout", "-q", "-b", "later")
    (wt / "c.txt").write_text("c\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "later work")
    _git(wt, "checkout", "-q", "master")
    _git(
        wt,
        "merge",
        "-q",
        "--no-ff",
        "later",
        "-m",
        "Merge pull request #90 from org/later\n\nFollow-up to (#7)\n",
    )
    bare = tmp_path / "mirror.git"
    _git(tmp_path, "clone", "-q", "--bare", str(wt), str(bare))
    return str(bare), sha7


@pytest.fixture
def fresh_mirror_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    review_brief_sources._mirror_cache.clear()


@pytest.mark.asyncio
async def test_mirror_merge_facts_finds_the_merge_by_subject_not_body_and_caches(
    mirror: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    fresh_mirror_cache: None,
) -> None:
    git_dir, sha7 = mirror
    from server.code.app.index import gitrepo

    calls: list[tuple[str, ...]] = []
    real_run = gitrepo.run

    async def counting_run(gd: str, *args: str, **kw: Any) -> str:
        calls.append(args)
        return await real_run(gd, *args, **kw)

    monkeypatch.setattr(gitrepo, "run", counting_run)
    facts = await review_brief_sources.mirror_merge_facts(git_dir, "master", 7)
    assert facts is not None
    # the merge OF #7, not the later merge whose body cites (#7) and comes first
    assert facts["merge_sha"] == sha7 and facts["pr_number"] == 7
    assert facts["title"] == "Fix the seventh thing" and facts["files"] == ["src/f.cpp"]
    assert facts["subject"] == "Merge pull request #7 from org/fix-7"
    assert len(calls) == 1 and calls[0][:2] == ("log", "--first-parent")
    assert "--grep=Merge pull request #7 from" in calls[0] and "--grep=(#7)" in calls[0]
    # #77's squash subject is its own PR, not a prefix match on #7
    facts77 = await review_brief_sources.mirror_merge_facts(git_dir, "master", 77)
    assert (
        facts77 is not None
        and facts77["title"] == "Seventy-seven (#77)"
        and facts77["files"] == ["b.txt"]
    )
    # a hit is cached: no second git call for #7
    again = await review_brief_sources.mirror_merge_facts(git_dir, "master", 7)
    assert again == facts and len(calls) == 2
    # a miss is cached for a while, then retried
    clock = [1000.0]
    assert (
        await review_brief_sources.mirror_merge_facts(git_dir, "master", 8, now=lambda: clock[0])
        is None
    )
    assert (
        await review_brief_sources.mirror_merge_facts(git_dir, "master", 8, now=lambda: clock[0])
        is None
    )
    assert len(calls) == 3
    clock[0] += settings.code_review_brief_mirror_miss_ttl_s + 1
    assert (
        await review_brief_sources.mirror_merge_facts(git_dir, "master", 8, now=lambda: clock[0])
        is None
    )
    assert len(calls) == 4
    # a sha-only read names its PR from the subject
    by_sha = await review_brief_sources.mirror_commit_facts(git_dir, sha7)
    assert by_sha is not None and by_sha["pr_number"] == 7 and by_sha["files"] == ["src/f.cpp"]
    root = (await real_run(git_dir, "rev-list", "--max-parents=0", "master")).strip()
    # the root has no ^1; the error propagates to the handler's catch
    with pytest.raises(gitrepo.GitError):
        await review_brief_sources.mirror_commit_facts(git_dir, root)
    # a sha the mirror does not hold, full or short, is a miss and no failure to note
    for absent in ("0123456789abcdef0123456789abcdef01234567", "abc1234"):
        assert await review_brief_sources.mirror_commit_facts(git_dir, absent) is None
    # a directory git cannot read is a failed mirror, which raises
    not_a_repo = Path(git_dir).parent / "not-a-repo"
    not_a_repo.mkdir()
    with pytest.raises(gitrepo.GitError):
        await review_brief_sources.mirror_commit_facts(str(not_a_repo), sha7)


@pytest.mark.asyncio
async def test_mirror_cache_is_bounded_and_evicts_the_least_recently_read_entry(
    monkeypatch: pytest.MonkeyPatch, fresh_mirror_cache: None
) -> None:
    from server.code.app.index import gitrepo

    async def no_merge(*_a: Any, **_k: Any) -> str:
        return ""

    monkeypatch.setattr(gitrepo, "run", no_merge)
    monkeypatch.setattr(review_brief_sources._mirror_cache, "_maxsize", 3)
    for n in (1, 2, 3, 1, 4):  # PR 1 read again before PR 4: PR 2 is the least recent
        assert await review_brief_sources.mirror_merge_facts("g", "master", n) is None
    cache = review_brief_sources._mirror_cache
    assert len(cache) == 3 and ("g", "master", 2) not in cache
    assert all(("g", "master", n) in cache for n in (1, 3, 4))


# ---- handler: ledger miss → mirror -------------------------------------------


class _LedgerlessRepo:
    def __init__(self) -> None:
        self.reads: list[tuple[int, str]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.stored: dict[str, Any] | None = None
        self.symbol_stamp = stage_stamps()["symbol"]
        self.stamp_detail = ""

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        # the rows are the running parser's unless a test says otherwise
        state = {"extractor_stamp_symbol": {"value": self.symbol_stamp}}
        if self.stamp_detail:
            state["extractor_stamp"] = {"value": "x", "detail": self.stamp_detail}
        return state

    async def review_brief(
        self, org: str, ns: str, *, pr_number: int = 0, merge_sha: str = ""
    ) -> dict[str, Any] | None:
        self.reads.append((pr_number, merge_sha))
        return self.stored

    async def pr_merge_facts(
        self,
        org: str,
        ns: str,
        *,
        pr_number: int = 0,
        merge_sha: str = "",
        within_head: bool = True,
    ) -> dict[str, Any] | None:
        return None  # the PR predates the backfill horizon

    # The build's reads answer: a failed one notes and leaves the brief unstored.
    async def file_rows_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, dict[str, Any]]:
        from server.code.app.index.ingest_parse import detect_lang

        return {p: {"lang": detect_lang(p, b""), "index_error": ""} for p in paths}

    async def functions_for_paths(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []  # the index holds no function of the PR's files

    async def caller_counts(self, *args: Any, **kwargs: Any) -> dict[str, dict[str, int]]:
        return {}

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.append((table, rows))

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return SHA


MIRROR_FACTS = {
    "pr_number": 74989,
    "merge_sha": MIRROR_SHA,
    "title": "Fix SSH exit codes",
    "subject": "Merge pull request #74989 from ClickHouse/fix-ssh",
    "files": ["src/Server/SSHPtyHandler.cpp"],
}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from server.code.app.symbol import impact

    impact._SYMBOL_STAGE_CACHE.clear()  # each test reads the stage state it sets
    h._HELD_REBUILDS.clear()
    state: dict[str, Any] = {
        "repo": _LedgerlessRepo(),
        "mirror": [],
        # commits the mirror holds that the indexed head (`get_state`) does not contain
        "outside_head": set(),
        "tracker": (
            "served",
            {
                "title": "Fix SSH client exit codes",
                "reviewers": ["oliver", "amir"],
                "author": "nora",
                "has_test": 1,
                "is_backport_pr": 0,
            },
        ),
    }
    monkeypatch.setattr(h, "require_code_intel", lambda: None)
    monkeypatch.setattr(h, "resolve_code_identity", lambda o, n: (ORG, NS))
    monkeypatch.setattr(
        h, "schedule_code_trace", lambda **kw: state.setdefault("traces", []).append(kw)
    )
    monkeypatch.setattr(h, "set_code_span_attributes", lambda **kw: None)
    monkeypatch.setattr(h, "CodeRepo", lambda: state["repo"])
    import server.code.domain.index.repos as repos_mod

    class _Cfg:
        git_dir = "/nonexistent/mirror.git"
        git_branch = "master"
        path_prefixes = ("src/", "tests/")

    monkeypatch.setattr(repos_mod, "repo_for_namespace", lambda o, n: _Cfg())

    async def _mirror(
        git_dir: str, branch: str, pr_number: int, **kw: Any
    ) -> dict[str, Any] | None:
        state["mirror"].append((git_dir, branch, pr_number))
        return dict(MIRROR_FACTS) if pr_number == 74989 else None

    async def _by_sha(git_dir: str, sha: str, **kw: Any) -> dict[str, Any] | None:
        state["mirror"].append((git_dir, "sha", sha))
        return dict(MIRROR_FACTS) if sha == MIRROR_SHA else None

    async def _tracker(org: str, ns: str, pr_number: int) -> tuple[str, dict[str, Any]]:
        return state["tracker"]

    monkeypatch.setattr(review_brief_sources, "mirror_merge_facts", _mirror)
    monkeypatch.setattr(review_brief_sources, "mirror_commit_facts", _by_sha)
    monkeypatch.setattr(review_brief_sources, "tracker_pr_facts", _tracker)
    monkeypatch.setattr(h, "call_code_op", _Calls())
    monkeypatch.setattr(
        review_brief_build,
        "datetime",
        type("D", (), {"now": staticmethod(lambda tz=None: _fixed_now())}),
    )

    async def _git_run(git_dir: str, *args: str, **kw: Any) -> str:
        if args[0] == "rev-parse":
            return PARENT + "\n"
        return DIFF

    async def _is_ancestor(git_dir: str, ancestor: str, descendant: str, **kw: Any) -> bool:
        return ancestor not in state["outside_head"]

    import server.code.app.index.gitrepo as gitrepo_mod

    monkeypatch.setattr(gitrepo_mod, "run", _git_run)
    monkeypatch.setattr(gitrepo_mod, "is_ancestor", _is_ancestor)
    commit_coverage.reset()  # the ancestry answers are remembered per (mirror, commit, head)
    import server.code.app.index.packs as packs_mod

    monkeypatch.setattr(packs_mod, "tracker_section_rows", _tracker_not_bound)
    return state


@pytest.mark.asyncio
async def test_ledger_miss_builds_from_the_mirror_discloses_it_and_stores_by_default(
    wired: dict[str, Any],
) -> None:
    out = await h.handle_code_review_brief(
        CodeReviewBriefInput(pr_number=74989, tier="full", consumer="clickgap")
    )
    assert out.source == "built_from_mirror" and out.ledger == "absent" and out.stored is True
    assert out.pr_number == 74989 and out.merge_sha == MIRROR_SHA
    assert wired["mirror"] == [("/nonexistent/mirror.git", "master", 74989)]
    assert out.provenance == {
        "source": "built_from_mirror",
        "ledger": "absent",
        "merge_commit": "mirror_first_parent",
        "files": "mirror_diff",
        "title": "tracker",
        "tracker": "served",
        "reviewers": ["oliver", "amir"],
        "author": "nora",
        "has_test": 1,
        "is_backport_pr": 0,
    }
    assert set(out.sections) == set(rb.SERVED_ORDER)
    assert out.decisions["randomized_setting"] is True
    repo = wired["repo"]
    assert [t for t, _ in repo.inserted] == ["code_review_briefs"]
    row = repo.inserted[0][1][0]
    assert row["pr_number"] == 74989 and row["merge_sha"] == MIRROR_SHA
    import json

    stored = json.loads(row["payload"])
    assert (
        stored["provenance"]["ledger"] == "absent"
        and stored["title"] == "Fix SSH client exit codes"
    )
    assert (
        wired["traces"][-1]["route"] == "brief_built_from_mirror"
        and wired["traces"][-1]["abstain"] is False
    )
    # the stored row, read back, is precomputed but still says the ledger was absent
    repo.stored = row

    async def _read(
        org: str, ns: str, *, pr_number: int = 0, merge_sha: str = ""
    ) -> dict[str, Any]:
        return row

    repo.review_brief = _read  # type: ignore[method-assign]
    out2 = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=74989))
    assert out2.source == "precomputed" and out2.ledger == "absent" and out2.stored is False
    assert out2.provenance["reviewers"] == ["oliver", "amir"] and len(repo.inserted) == 1


@pytest.mark.asyncio
async def test_measurement_consumer_and_store_false_never_store(wired: dict[str, Any]) -> None:
    repo = wired["repo"]
    out = await h.handle_code_review_brief(
        CodeReviewBriefInput(pr_number=74989, consumer="eval-b12")
    )
    assert out.source == "built_from_mirror" and out.stored is False and repo.inserted == []
    out = await h.handle_code_review_brief(
        CodeReviewBriefInput(pr_number=74989, consumer="clickgap", store=False)
    )
    assert out.source == "built_from_mirror" and out.stored is False and repo.inserted == []
    for label in ("*", "-", "latency-bench"):
        out = await h.handle_code_review_brief(
            CodeReviewBriefInput(pr_number=74989, consumer=label)
        )
        assert out.stored is False and repo.inserted == []
    out = await h.handle_code_review_brief(
        CodeReviewBriefInput(pr_number=74989, consumer="clickgap", store=True)
    )
    assert out.stored is True and len(repo.inserted) == 1


@pytest.mark.asyncio
async def test_tracker_absent_leaves_the_mirror_title_and_no_reviewers(
    wired: dict[str, Any],
) -> None:
    wired["tracker"] = ("not_bound", {})
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=74989, consumer="eval-x"))
    assert out.provenance["title"] == "mirror" and out.provenance["tracker"] == "not_bound"
    assert out.provenance["reviewers"] == [] and out.provenance["has_test"] == -1
    wired["tracker"] = ("restricted", {})
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=74989, consumer="eval-x"))
    assert out.provenance["tracker"] == "restricted" and out.provenance["reviewers"] == []


@pytest.mark.asyncio
async def test_a_sha_only_read_without_a_ledger_row_asks_the_mirror_for_the_commit(
    wired: dict[str, Any],
) -> None:
    out = await h.handle_code_review_brief(
        CodeReviewBriefInput(merge_sha=MIRROR_SHA.upper(), consumer="eval-x")
    )
    assert out.source == "built_from_mirror" and out.pr_number == 74989 and out.ledger == "absent"
    assert wired["mirror"] == [("/nonexistent/mirror.git", "sha", MIRROR_SHA)]


@pytest.mark.asyncio
async def test_mirror_miss_flag_off_and_git_failure_are_missing(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=1, consumer="eval-x"))
    assert (
        out.source == "missing"
        and out.ledger == ""
        and out.provenance == {}
        and out.stored is False
    )
    assert wired["traces"][-1]["abstain"] is True

    async def _boom(*a: Any, **kw: Any) -> dict[str, Any] | None:
        raise RuntimeError("git timed out")

    monkeypatch.setattr(review_brief_sources, "mirror_merge_facts", _boom)
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=74989, consumer="eval-x"))
    assert out.source == "missing" and wired["repo"].inserted == []


def _answer(out: CodeReviewBriefOutput) -> dict[str, Any]:
    return out.model_dump(exclude={"trace_run_id", "pr_number", "merge_sha"})


@pytest.mark.asyncio
async def test_a_merge_the_indexed_head_does_not_contain_answers_as_an_unknown_pr(
    wired: dict[str, Any],
) -> None:
    """The mirror's branch runs ahead of an index of an older commit. A PR merged after
    the indexed head is found on the mirror and answered as a PR nobody knows, by its
    number and by its merge commit; nothing of it is built or stored."""
    unknown = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=1, tier="full"))
    wired["outside_head"].add(MIRROR_SHA)
    by_number = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=74989, tier="full"))
    by_sha = await h.handle_code_review_brief(
        CodeReviewBriefInput(merge_sha=MIRROR_SHA, tier="full")
    )
    assert wired["mirror"][-2:] == [
        ("/nonexistent/mirror.git", "master", 74989),
        ("/nonexistent/mirror.git", "sha", MIRROR_SHA),
    ]
    assert by_number.source == by_sha.source == "missing"
    assert _answer(by_number) == _answer(by_sha) == _answer(unknown)
    assert (by_number.pr_number, by_number.merge_sha) == (74989, "")
    assert (by_sha.pr_number, by_sha.merge_sha) == (0, MIRROR_SHA)
    assert wired["repo"].inserted == []
    assert wired["traces"][-1]["abstain"] is True and wired["traces"][-1]["returned_ids"] == []


@pytest.mark.asyncio
async def test_a_stored_mirror_brief_is_served_only_while_the_head_holds_its_merge(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A brief built from the mirror has no ledger row for the point read's bound to
    place, so its merge commit is asked of the mirror. Stored while the head held the
    merge, it is not served once the namespace indexes an older commit."""
    built = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=74989, tier="full"))
    assert built.source == "built_from_mirror" and built.stored
    [(_table, [row])] = wired["repo"].inserted
    wired["repo"].stored = row

    async def _on_this_host(cfg: Any) -> str:
        return "/nonexistent/mirror.git"

    monkeypatch.setattr(h, "present_dir", _on_this_host)
    served = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=74989, tier="full"))
    assert served.source == "precomputed" and served.ledger == "absent"
    assert served.sections == built.sections

    wired["outside_head"].add(MIRROR_SHA)
    commit_coverage.reset()
    gone = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=74989, tier="full"))
    assert gone.source == "missing" and gone.sections == {} and gone.merge_sha == ""

    async def _no_mirror_here(cfg: Any) -> str:
        return ""

    # A host without the mirror cannot ask: it serves what the bounded point read returned.
    monkeypatch.setattr(h, "present_dir", _no_mirror_here)
    kept = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=74989, tier="full"))
    assert kept.source == "precomputed"


# ---- a brief stored at an older payload version ------------------------------
# A made-up Python repository: none of the conventions of the repository above.

DEMO_ORG, DEMO_NS = "acme", "code-greeter"
DEMO_SHA = "a1" * 20
DEMO_PARENT = "b2" * 20
DEMO_FACTS = {
    "pr_number": 42,
    "merge_sha": DEMO_SHA,
    "title": "Greet by first name",
    "subject": "Greet by first name (#42)",
    "files": ["greeter/core.py", "checks/core_check.py"],
}
DEMO_DIFF = """diff --git a/greeter/core.py b/greeter/core.py
--- a/greeter/core.py
+++ b/greeter/core.py
@@ -3,2 +3,2 @@ def greet(name):
     \"\"\"Say hello.\"\"\"
-    return f"Hello {name}"
+    return f"Hello {name.split()[0]}"
diff --git a/checks/core_check.py b/checks/core_check.py
--- a/checks/core_check.py
+++ b/checks/core_check.py
@@ -1 +1,2 @@
 from greeter.core import greet
+assert greet("Ada Lovelace") == "Hello Ada"
"""


async def _demo_calls(op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The code ops over the made-up repository: one touched function, named by a check."""
    assert (body["org"], body["namespace"]) == (DEMO_ORG, DEMO_NS)
    if op == "code.impact":
        fn = {"qualified_name": "greeter.core.greet", "path": "greeter/core.py"}
        return {
            "touched_symbols": [{**fn, "start_line": 1, "tier": "treesitter", "via": "span"}],
            "by_hop_counts": {1: 1},
            "verdict": "",
            "epistemic": "exact",
            "causes": [],
            "paths_seen": [{"path": "greeter/core.py", "class": "src"}],
        }
    if op == "code.coverage_claim":
        check = {"test_path": "checks/core_check.py", "tier": "exact_scoped"}
        return {"verdict": "covered_by", "strongest_tier": "exact_scoped", "tests": [check]}
    if op == "code.symbol_history":
        return {"verdict": "history", "summary": {"prs_total": 1, "fix_prs": 0}, "prs": []}
    return {"verdict": "none"}


@pytest.fixture
def demo(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import server.code.app.index.gitrepo as gitrepo_mod
    import server.code.domain.index.repos as repos_mod

    class _DemoCfg:
        git_dir = "/nonexistent/greeter.git"
        git_branch = "trunk"
        path_prefixes = ("greeter/", "checks/")

    async def _mirror(git_dir: str, branch: str, pr_number: int, **kw: Any) -> Any:
        wired["mirror"].append((git_dir, branch, pr_number))
        return dict(DEMO_FACTS) if pr_number == 42 else None

    async def _by_sha(git_dir: str, merge_sha: str, **kw: Any) -> Any:
        wired["mirror"].append((git_dir, merge_sha))
        return dict(DEMO_FACTS) if merge_sha == DEMO_SHA else None

    async def _git_run(git_dir: str, *args: str, **kw: Any) -> str:
        if args[0] == "rev-parse":
            return DEMO_PARENT + "\n"
        return DEMO_DIFF if args[0] == "diff" else ""

    monkeypatch.setattr(h, "resolve_code_identity", lambda o, n: (DEMO_ORG, DEMO_NS))
    monkeypatch.setattr(repos_mod, "repo_for_namespace", lambda o, n: _DemoCfg())
    monkeypatch.setattr(review_brief_sources, "mirror_merge_facts", _mirror)
    monkeypatch.setattr(review_brief_sources, "mirror_commit_facts", _by_sha)
    monkeypatch.setattr(h, "call_code_op", _demo_calls)

    async def _holds(git_dir: str, sha: str, **kw: Any) -> bool:
        return sha == DEMO_SHA

    monkeypatch.setattr(gitrepo_mod, "run", _git_run)
    monkeypatch.setattr(gitrepo_mod, "holds_commit", _holds)
    return wired


STALE = f"code.review_brief: stale_brief_served ({h.REBUILD_FAILED})"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The clock of the TTL caches, the rebuild hold's among them, moved only by the test;
    the event loop keeps the real one."""
    from server.core import ttl_cache

    c = ManualClock(t=time.monotonic())
    monkeypatch.setattr(ttl_cache, "time", c)
    return c


def _probe_mirror_and_placement(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each `holds_commit` and `placement_held` call a read makes."""
    import server.code.app.index.gitrepo as gitrepo_mod

    calls: list[str] = []

    async def _holds(git_dir: str, sha: str, **kw: Any) -> bool:
        calls.append("holds_commit")
        return sha == DEMO_SHA

    async def _placement(*args: Any) -> bool:
        calls.append("placement_held")
        return False

    monkeypatch.setattr(gitrepo_mod, "holds_commit", _holds)
    monkeypatch.setattr(h, "placement_held", _placement)
    return calls


async def _stale_row(state: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """The stored row of the PR's brief as an older build wrote it: payload version 2."""
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=42, tier="full"))
    assert out.stored, out
    [(_table, [row])] = state["repo"].inserted
    state["repo"].inserted.clear()
    state["mirror"].clear()
    payload = {**json.loads(row["payload"]), "v": 2, **extra}
    return {**row, "payload": json.dumps(payload)}


async def _read(**kw: Any) -> tuple[CodeReviewBriefOutput, list[str]]:
    from server.observability import degradations

    # every stored section; the rationale, read on each call, has no trunk to read here
    sections = [n for n in rb.SECTION_ORDER if n != "tracker"]
    with degradations.scoped():
        out = await h.handle_code_review_brief(
            CodeReviewBriefInput(pr_number=42, tier="full", sections=sections, **kw)
        )
        return out, degradations.current()


@pytest.mark.asyncio
async def test_a_brief_stored_at_an_older_version_is_rebuilt_once_and_stored_in_its_place(
    demo: dict[str, Any],
) -> None:
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    stale, _ = await _read(store=False)
    assert stale.source == "precomputed" and "brief:v2" in stale.verdict_causes

    out, notes = await _read()
    assert out.source == "built_from_mirror" and out.stored is True and notes == []
    assert not any(c.startswith("brief:") for c in out.verdict_causes)
    assert demo["mirror"] == [("/nonexistent/greeter.git", DEMO_SHA)]
    assert out.provenance["merge_commit"] == "named_commit"  # the stored row's commit
    [(_table, [row])] = repo.inserted
    assert (row["pr_number"], row["merge_sha"]) == (42, DEMO_SHA)
    assert json.loads(row["payload"])["v"] == rb.PAYLOAD_VERSION
    # the rebuilt row is the one the next read finds: served as stored, nothing built
    repo.stored = row
    again, notes = await _read()
    assert again.source == "precomputed" and notes == [] and len(repo.inserted) == 1
    assert (again.verdict, again.verdict_causes) == (out.verdict, out.verdict_causes)


@pytest.mark.asyncio
async def test_a_ledger_backed_brief_is_rebuilt_from_its_ledger_row(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)

    asked: list[dict[str, Any]] = []

    async def _ledger(org: str, ns: str, **kw: Any) -> dict[str, Any]:
        asked.append(kw)
        return {**DEMO_FACTS, "merge_sha": DEMO_SHA.encode("ascii")}

    monkeypatch.setattr(repo, "pr_merge_facts", _ledger)
    out, notes = await _read()
    assert out.source == "built" and out.ledger == "present" and out.stored is True
    assert notes == [] and demo["mirror"] == []
    assert asked[0] == {"pr_number": 42, "merge_sha": DEMO_SHA}  # the row's own key
    assert json.loads(repo.inserted[0][1][0]["payload"])["v"] == rb.PAYLOAD_VERSION


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["reviewer", "eval-b12"])
async def test_a_read_that_may_not_store_serves_the_stale_brief_unbuilt(
    demo: dict[str, Any], consumer: str
) -> None:
    """A rebuild nobody stores would run again on every read: a read that does not store
    serves the stored brief."""
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    store = consumer != "reviewer"  # the measurement label never stores, whatever it passes
    out, notes = await _read(consumer=consumer, store=store)
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    assert notes == ["code.review_brief: stale_brief_served (not stored by this read)"]
    assert demo["mirror"] == [] and repo.inserted == []


@pytest.mark.asyncio
async def test_a_host_without_the_merge_serves_the_stale_brief_unbuilt_and_unmarked(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host with no mirror, or whose mirror has yet to fetch the merge, builds nothing
    and writes no marker, so a read on a host that holds the merge still builds it."""
    import server.code.app.index.gitrepo as gitrepo_mod

    repo = demo["repo"]
    repo.stored = await _stale_row(demo)

    async def _no_mirror_here(cfg: Any) -> str:
        return ""

    with monkeypatch.context() as m:
        m.setattr(h, "present_dir", _no_mirror_here)
        out, notes = await _read()
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    assert notes == ["code.review_brief: stale_brief_served (no mirror on this host)"]
    assert demo["mirror"] == [] and repo.inserted == []

    async def _not_fetched(git_dir: str, sha: str, **kw: Any) -> bool:
        return False

    async def _unreadable(git_dir: str, sha: str, **kw: Any) -> bool:
        raise gitrepo_mod.GitError("fatal: not a git repository", returncode=128)

    async def _unstarted(git_dir: str, sha: str, **kw: Any) -> bool:
        raise OSError(24, "Too many open files")

    for holds, cause in (
        (_not_fetched, "merge not on this host's mirror"),
        (_unreadable, "mirror unreadable"),
        (_unstarted, "mirror unreadable"),
    ):
        with monkeypatch.context() as m:
            m.setattr(gitrepo_mod, "holds_commit", holds)
            out, notes = await _read()
        assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
        assert notes == [f"code.review_brief: stale_brief_served ({cause})"]
        assert demo["mirror"] == [] and repo.inserted == []

    out, _ = await _read()  # the host that holds the merge builds it
    assert out.source == "built_from_mirror" and out.stored is True


def _diff_fails(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make the mirror's diff reads fail; the notes a build then records."""
    import server.code.app.index.gitrepo as gitrepo_mod

    async def _run(git_dir: str, *args: str, **kw: Any) -> str:
        if args[0] == "rev-parse":
            return DEMO_PARENT + "\n"
        raise RuntimeError("git diff failed")

    monkeypatch.setattr(gitrepo_mod, "run", _run)
    return ["git_mirror: diff_unread (RuntimeError)", "git_mirror: drift_unread (RuntimeError)"]


def _builds_nothing(demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make the mirror name another PR at the merge commit, so a rebuild builds nothing;
    the note a read of the marked row then serves."""

    async def _names_43(git_dir: str, merge_sha: str, **kw: Any) -> Any:
        demo["mirror"].append((git_dir, merge_sha))
        return {**DEMO_FACTS, "pr_number": 43}

    monkeypatch.setattr(review_brief_sources, "mirror_commit_facts", _names_43)
    return [h.BRIEF_MISSING]


@pytest.mark.asyncio
async def test_a_rebuild_that_is_not_stored_writes_no_marker_and_builds_again_later(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """A build whose diff cannot be read is not stored, and a later build may store it:
    the stale brief is served with the build's notes and written nowhere, the server
    process serves it unbuilt for `PROBE_ERROR_TTL_S`, and a read after that builds again."""
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    with monkeypatch.context() as m:
        built = _diff_fails(m)
        out, notes = await _read()
        assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
        assert notes == [STALE, *built]
        assert len(demo["mirror"]) == 1 and repo.inserted == []

        # a read during the hold, a second before it lapses, starts no git call and reads
        # no placement
        calls = _probe_mirror_and_placement(m)
        clock.advance(PROBE_ERROR_TTL_S - 1)
        out, again = await _read()
        assert out.source == "precomputed" and again == notes and calls == []
        assert len(demo["mirror"]) == 1 and repo.inserted == []
    clock.advance(2)
    out, notes = await _read()
    assert out.source == "built_from_mirror" and out.stored is True and notes == []
    assert len(demo["mirror"]) == 2 and len(repo.inserted) == 1


@pytest.mark.asyncio
async def test_a_rebuild_whose_tracker_read_times_out_builds_again_later(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """A rebuild whose function history could not read the tracker (a read past its budget)
    is not stored and writes no marker; a read after the hold, with the tracker answering,
    stores the rebuilt brief."""
    from server.observability import degradations

    repo = demo["repo"]
    repo.stored = await _stale_row(demo)

    async def _tracker_slow(op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await _demo_calls(op, body)
        if op == "code.symbol_history":
            degradations.partial("tracker", "symbol_facts_unread", "issues_naming exceeded")
            out |= {"tracker_unavailable": True, "tracker_namespace": "qa-demo"}
        return out

    with monkeypatch.context() as m:
        m.setattr(h, "call_code_op", _tracker_slow)
        out, notes = await _read()
        assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
        assert notes == [STALE, "tracker: symbol_facts_unread (issues_naming exceeded)"]
        assert repo.inserted == []
        builds = len(demo["mirror"])
        clock.advance(PROBE_ERROR_TTL_S - 1)
        _out, again = await _read()
        assert again == notes and len(demo["mirror"]) == builds and repo.inserted == []
    clock.advance(2)
    out, notes = await _read()
    assert out.source == "built_from_mirror" and out.stored is True and notes == []
    [(_table, [row])] = repo.inserted
    assert json.loads(row["payload"])["v"] == rb.PAYLOAD_VERSION


@pytest.mark.asyncio
async def test_a_rebuild_unstored_without_a_note_serves_brief_unstored_and_builds_later(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """A rebuild that comes back unstored and noted nothing (a section read that failed
    only in its section) serves the stored brief with `brief_unstored`, writes no marker,
    and is held until a read after the hold builds again."""
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    builds: list[str] = []

    async def _unstored(*args: Any, **kw: Any) -> h._Served:
        builds.append(kw["sha"])
        return h._Served({"stored": False}, "built_from_mirror")

    with monkeypatch.context() as m:
        m.setattr(h, "_build_at", _unstored)
        for wait in (0, PROBE_ERROR_TTL_S - 1):
            clock.advance(wait)
            out, notes = await _read()
            assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
            assert notes == [STALE, h.BRIEF_UNSTORED]
            assert len(builds) == 1 and repo.inserted == []
    clock.advance(2)
    out, notes = await _read()
    assert out.source == "built_from_mirror" and out.stored is True and notes == []
    assert len(repo.inserted) == 1


@pytest.mark.asyncio
async def test_a_read_during_a_rebuild_serves_the_stored_brief_and_does_not_build(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of a row another read is rebuilding serves the stored brief, unbuilt; the
    running build then stores, and the next read is served the stored rebuild."""
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    building, release = asyncio.Event(), asyncio.Event()

    async def _slow_history(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "code.symbol_history":
            building.set()
            await release.wait()
        return await _demo_calls(op, body)

    monkeypatch.setattr(h, "call_code_op", _slow_history)
    first = asyncio.create_task(_read())
    await asyncio.wait_for(building.wait(), 5)
    builds = len(demo["mirror"])
    out, notes = await asyncio.wait_for(_read(), 5)  # a second build would wait on release
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    assert notes == [f"code.review_brief: stale_brief_served ({h.REBUILD_RUNNING})"]
    assert len(demo["mirror"]) == builds and repo.inserted == []
    release.set()
    out, notes = await first
    assert out.source == "built_from_mirror" and out.stored is True and notes == []
    [(_table, [row])] = repo.inserted
    builds = len(demo["mirror"])
    repo.stored = row
    out, notes = await _read()
    assert out.source == "precomputed" and notes == [] and len(demo["mirror"]) == builds


@pytest.mark.asyncio
async def test_two_reads_arriving_together_build_a_stale_row_once(
    demo: dict[str, Any],
) -> None:
    """Two reads of a stale row started together build it once: the first holds the row
    before its mirror and placement checks, and the second serves the stored brief. The
    next read is served the stored rebuild."""
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    (a, a_notes), (b, b_notes) = await asyncio.gather(_read(), _read())
    assert {a.source, b.source} == {"built_from_mirror", "precomputed"}
    assert sorted([a_notes, b_notes]) == [
        [],
        [f"code.review_brief: stale_brief_served ({h.REBUILD_RUNNING})"],
    ]
    [(_table, [row])] = repo.inserted
    assert len(demo["mirror"]) == 1
    repo.stored = row
    out, notes = await _read()
    assert out.source == "precomputed" and notes == [] and len(demo["mirror"]) == 1


@pytest.mark.asyncio
async def test_a_cancelled_rebuild_leaves_no_hold(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuild cancelled mid-build (its caller went away) drops its hold, so the next
    read builds."""
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    building = asyncio.Event()

    async def _stuck_history(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "code.symbol_history":
            building.set()
            await asyncio.Event().wait()
        return await _demo_calls(op, body)

    with monkeypatch.context() as m:
        m.setattr(h, "call_code_op", _stuck_history)
        first = asyncio.create_task(_read())
        await asyncio.wait_for(building.wait(), 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    out, notes = await _read()
    assert out.source == "built_from_mirror" and out.stored is True and notes == []


@pytest.mark.asyncio
async def test_an_older_builds_rebuilt_for_marker_does_not_stop_a_rebuild(
    demo: dict[str, Any],
) -> None:
    """A row marked under `rebuilt_for`, the key an older build writes, is built again
    (rolling-upgrades rule 103)."""
    repo = demo["repo"]
    marked = {"rebuilt_for": rb.PAYLOAD_VERSION, "rebuild_notes": ["tracker: x"]}
    repo.stored = await _stale_row(demo, **marked)
    out, notes = await _read()
    assert out.source == "built_from_mirror" and out.stored is True and notes == []


@pytest.mark.asyncio
async def test_a_marker_over_an_older_builds_marker_keeps_rebuilt_for(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row an older build marked under `rebuilt_for` keeps that key when this build finds
    nothing and marks it, so the older build still serves it without building it
    (rolling-upgrades rule 103)."""
    repo = demo["repo"]
    marked = {"rebuilt_for": rb.PAYLOAD_VERSION, "rebuild_notes": ["tracker: x"]}
    repo.stored = stale = await _stale_row(demo, **marked)
    _builds_nothing(demo, monkeypatch)
    out, _notes = await _read()
    assert out.source == "precomputed"
    [(_table, [row])] = repo.inserted
    payload = json.loads(row["payload"])
    assert payload == {**json.loads(stale["payload"]), h.FOUND_NOTHING_FOR: rb.PAYLOAD_VERSION}


@pytest.mark.asyncio
async def test_a_rebuild_that_builds_nothing_is_tried_once_per_version(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that finds no brief to build is served stale with the cause, and the row is
    written again with the version that tried, so the next read of that version builds
    nothing; a newer build's version tries again."""
    repo = demo["repo"]
    repo.stored = stale = await _stale_row(demo)
    missing_notes = _builds_nothing(demo, monkeypatch)
    out, notes = await _read()
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    assert notes == [STALE, *missing_notes]
    assert len(demo["mirror"]) == 1
    [(_table, [row])] = repo.inserted
    assert json.loads(row["payload"]) == {
        **json.loads(stale["payload"]),
        h.FOUND_NOTHING_FOR: rb.PAYLOAD_VERSION,
    }
    # one above the row it replaces, so a rebuild stored by another replica still wins;
    # read again and written under the row's own key, every other column as it was
    assert row["version"] == stale["version"] + 1
    assert repo.reads[-1] == (42, DEMO_SHA)
    kept = ("pr_number", "merge_sha", "sections", "indexed_commit", "tokens", "build_ms")
    assert {k: row[k] for k in kept} == {k: stale[k] for k in kept}
    repo.stored = row
    again, notes = await _read()
    assert again.source == "precomputed" and again.sections == out.sections
    assert notes == [STALE, *missing_notes]
    assert len(demo["mirror"]) == 1 and len(repo.inserted) == 1

    monkeypatch.setattr(rb, "PAYLOAD_VERSION", rb.PAYLOAD_VERSION + 1)
    await _read()
    assert len(demo["mirror"]) == 2 and len(repo.inserted) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["not_stored", "held", "found_nothing"])
async def test_a_stale_brief_is_never_complete(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A stale brief is served with `stale_brief_served`, whether the read did not build it,
    its rebuild failed and is held, or a build found nothing to replace it with."""
    demo["repo"].stored = await _stale_row(
        demo, **({h.FOUND_NOTHING_FOR: rb.PAYLOAD_VERSION} if case == "found_nothing" else {})
    )
    if case == "held":
        _diff_fails(monkeypatch)
    out, notes = await _read(**({"store": False} if case == "not_stored" else {}))
    assert out.source == "precomputed" and out.complete is False
    assert any(n.startswith("code.review_brief: stale_brief_served") for n in notes)


@pytest.mark.asyncio
async def test_a_rebuild_that_builds_nothing_writes_nothing_over_a_newer_or_a_deleted_row(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read again after the build: a brief another replica stored meanwhile is served, a
    marker a build of this or a newer version wrote meanwhile is kept, and a row deleted
    meanwhile is not brought back."""
    repo = demo["repo"]
    stale = await _stale_row(demo)
    fresh_payload = {**json.loads(stale["payload"]), "v": rb.PAYLOAD_VERSION}
    fresh = {**stale, "payload": json.dumps(fresh_payload)}
    old = json.loads(stale["payload"])

    def _marked(version: int) -> dict[str, Any]:
        return {**stale, "payload": json.dumps({**old, h.FOUND_NOTHING_FOR: version})}

    missing_notes = _builds_nothing(demo, monkeypatch)
    # stored meanwhile: a brief, a marker of this or a newer version, no row
    for after in (fresh, _marked(rb.PAYLOAD_VERSION), _marked(rb.PAYLOAD_VERSION + 1), None):
        reads = iter([stale, after])

        async def _point_read(
            org: str, ns: str, *, _reads: Any = reads, **kw: Any
        ) -> dict[str, Any] | None:
            return next(_reads)

        monkeypatch.setattr(repo, "review_brief", _point_read)
        out, notes = await _read()
        assert out.source == "precomputed" and repo.inserted == []
        if after is fresh:
            assert notes == [] and "brief:v2" not in out.verdict_causes
        else:
            assert notes == [STALE, *missing_notes] and "brief:v2" in out.verdict_causes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [TimeoutError("ledger timed out"), OverloadedError("pool busy", retry_after_s=1)],
    ids=["timed-out", "refused"],
)
async def test_a_rebuild_whose_ledger_read_raises_builds_again_later(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, clock: ManualClock, error: Exception
) -> None:
    """A rebuild that raises on a read that may answer later, a refusal of a busy pool
    included, serves the stored brief and writes no marker; a read after the hold builds
    and stores it."""
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)

    calls: list[int] = []

    async def _ledger_down(org: str, ns: str, **kw: Any) -> None:
        calls.append(1)
        raise error

    with monkeypatch.context() as m:
        m.setattr(repo, "pr_merge_facts", _ledger_down)
        for wait in (0, PROBE_ERROR_TTL_S - 1):
            clock.advance(wait)
            out, notes = await _read()
            assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
            assert notes == [STALE, f"code.review_brief: brief_missing ({caller_text(error)})"]
            assert len(calls) == 1 and repo.inserted == []
    clock.advance(2)
    out, notes = await _read()
    assert out.source == "built_from_mirror" and out.stored is True and notes == []
    assert len(repo.inserted) == 1


@pytest.mark.asyncio
async def test_a_rebuild_whose_mirror_lacks_a_moved_head_marks_nothing(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The indexed head moves between the point read and the rebuild's mirror lookup, to a
    commit this mirror has not fetched yet: the rebuild notes the unread ancestry and
    writes no marker, so a read once the mirror holds the head builds it."""
    import server.code.app.index.gitrepo as gitrepo_mod

    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    moved = "f" * 40
    heads = iter([SHA])

    async def _moving_head(org: str, ns: str, key: str) -> str:
        return next(heads, moved) if key == "git_head" else SHA

    async def _is_ancestor(git_dir: str, ancestor: str, descendant: str, **kw: Any) -> Any:
        return None if descendant == moved else True

    monkeypatch.setattr(repo, "get_state", _moving_head)
    monkeypatch.setattr(gitrepo_mod, "is_ancestor", _is_ancestor)
    out, notes = await _read()
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    unread = "git_mirror: ancestry_unread (merge not placed under the indexed head)"
    assert notes == [STALE, unread] and repo.inserted == []


@pytest.mark.asyncio
async def test_a_miss_whose_mirror_lacks_the_indexed_head_notes_the_unread_ancestry(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read with no stored row, whose indexed head is a commit this mirror has not
    fetched yet, is missing and notes the unread ancestry; nothing is stored."""
    import server.code.app.index.gitrepo as gitrepo_mod

    repo = demo["repo"]
    unfetched = "f" * 40

    async def _head(org: str, ns: str, key: str) -> str:
        return unfetched if key == "git_head" else SHA

    async def _is_ancestor(git_dir: str, ancestor: str, descendant: str, **kw: Any) -> Any:
        return None if descendant == unfetched else True

    monkeypatch.setattr(repo, "get_state", _head)
    monkeypatch.setattr(gitrepo_mod, "is_ancestor", _is_ancestor)
    out, notes = await _read()
    assert out.source == "missing" and repo.inserted == []
    assert notes == ["git_mirror: ancestry_unread (merge not placed under the indexed head)"]


@pytest.mark.asyncio
async def test_a_timed_out_ancestry_read_notes_the_git_error(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ancestry read against a moved head times out: the git error is noted with the
    unplaced merge, and the rebuild writes no marker."""
    import server.code.app.index.gitrepo as gitrepo_mod

    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    moved = "f" * 40
    heads = iter([SHA])

    async def _moving_head(org: str, ns: str, key: str) -> str:
        return next(heads, moved) if key == "git_head" else SHA

    async def _is_ancestor(git_dir: str, ancestor: str, descendant: str, **kw: Any) -> Any:
        if descendant == moved:
            raise gitrepo_mod.GitError("git merge-base --is-ancestor timed out")
        return True

    monkeypatch.setattr(repo, "get_state", _moving_head)
    monkeypatch.setattr(gitrepo_mod, "is_ancestor", _is_ancestor)
    out, notes = await _read()
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    unread = "git_mirror: ancestry_unread (merge not placed under the indexed head)"
    assert notes == [STALE, "git_mirror: ancestry_unread (GitError)", unread]
    assert repo.inserted == []


@pytest.mark.asyncio
async def test_a_rebuild_whose_mirror_lookup_fails_builds_again_later(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """A rebuild of a mirror-built brief whose mirror lookup raises a git error notes it and
    writes no marker; the next read serves the same notes unbuilt, and a read after the
    hold builds and stores it."""
    from server.code.app.index.gitrepo import GitError

    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    provenance = json.loads(repo.stored["payload"])["provenance"]
    assert provenance["ledger"] == review_brief_sources.LEDGER_ABSENT
    calls: list[int] = []

    async def _git_fails(git_dir: str, merge_sha: str, **kw: Any) -> None:
        calls.append(1)
        raise GitError("git log failed")

    with monkeypatch.context() as m:
        m.setattr(review_brief_sources, "mirror_commit_facts", _git_fails)
        for wait in (0, PROBE_ERROR_TTL_S - 1):
            clock.advance(wait)
            out, notes = await _read()
            assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
            assert notes == [STALE, "git_mirror: brief_missing (GitError)"]
            assert len(calls) == 1 and repo.inserted == []
    clock.advance(2)
    out, notes = await _read()
    assert out.source == "built_from_mirror" and out.stored is True and notes == []
    assert len(repo.inserted) == 1


@pytest.mark.asyncio
async def test_a_marker_that_cannot_be_written_serves_the_stored_brief_and_tries_again(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    missing_notes = _builds_nothing(demo, monkeypatch)

    async def _store_down(table: str, rows: list[dict[str, Any]]) -> None:
        raise TimeoutError("insert timed out")

    monkeypatch.setattr(repo, "insert_rows", _store_down)
    for builds in (1, 2):
        out, notes = await _read()
        assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
        assert notes == [STALE, *missing_notes]
        assert len(demo["mirror"]) == builds  # unmarked, the next read builds again


@pytest.mark.asyncio
async def test_a_stored_rebuild_keeps_the_notes_its_lookup_recorded(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A note the rebuild records before its build (here the mirror lookup) reaches the
    caller's `degraded` when the rebuilt brief is stored."""
    from server.observability import degradations

    repo = demo["repo"]
    repo.stored = await _stale_row(demo)

    async def _by_sha_noted(git_dir: str, merge_sha: str, **kw: Any) -> Any:
        degradations.partial("git_mirror", "lookup_slow", "a test note")
        return dict(DEMO_FACTS)

    monkeypatch.setattr(review_brief_sources, "mirror_commit_facts", _by_sha_noted)
    out, notes = await _read()
    assert out.source == "built_from_mirror" and out.stored is True
    assert notes == ["git_mirror: lookup_slow (a test note)"]


@pytest.mark.asyncio
async def test_a_merge_commit_that_names_another_pr_marks_the_stale_row(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A merge commit whose subject names another PR is no build of this row: nothing is
    built, the stale row is marked, and the next read builds nothing."""
    repo = demo["repo"]
    repo.stored = stale = await _stale_row(demo)
    missing_notes = _builds_nothing(demo, monkeypatch)
    out, notes = await _read()
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    assert notes == [STALE, *missing_notes]
    [(_table, [marker])] = repo.inserted
    assert (marker["pr_number"], marker["merge_sha"]) == (42, DEMO_SHA)
    assert marker["version"] == stale["version"] + 1
    repo.stored = marker
    again, _ = await _read()
    assert again.source == "precomputed" and len(repo.inserted) == 1 and len(demo["mirror"]) == 1


@pytest.mark.asyncio
async def test_a_miss_that_names_a_commit_of_another_pr_is_missing(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of PR 42 at a merge commit whose subject names PR 43 builds nothing."""
    repo = demo["repo"]

    async def _names_43(git_dir: str, merge_sha: str, **kw: Any) -> Any:
        return {**DEMO_FACTS, "pr_number": 43}

    monkeypatch.setattr(review_brief_sources, "mirror_commit_facts", _names_43)
    out, _ = await _read(merge_sha=DEMO_SHA)
    assert out.source == "missing" and repo.inserted == []


@pytest.mark.asyncio
async def test_a_stale_brief_names_its_cause_when_the_build_filled_the_note_cap(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.observability import degradations

    demo["repo"].stored = await _stale_row(demo)

    async def _noisy_miss(git_dir: str, merge_sha: str, **kw: Any) -> Any:
        for i in range(12):
            degradations.partial("git_mirror", f"read_{i}", "a test note")
        return None

    monkeypatch.setattr(review_brief_sources, "mirror_commit_facts", _noisy_miss)
    out, notes = await _read()
    assert out.source == "precomputed" and notes[0] == STALE
    assert notes[1] == "git_mirror: read_0 (a test note)"


@pytest.mark.asyncio
async def test_a_read_by_merge_commit_alone_rebuilds_the_row_at_its_merge_commit(
    demo: dict[str, Any],
) -> None:
    """A rebuild asks the mirror for the row's own merge commit, not the PR's number, so
    the brief is stored under the row's key."""
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    out = await h.handle_code_review_brief(CodeReviewBriefInput(merge_sha=DEMO_SHA, tier="full"))
    assert out.source == "built_from_mirror" and out.stored is True and out.pr_number == 42
    [(_table, [row])] = repo.inserted
    assert (row["pr_number"], row["merge_sha"]) == (42, DEMO_SHA)
    assert repo.reads[-1] == (0, DEMO_SHA)
    assert demo["mirror"] == [("/nonexistent/greeter.git", DEMO_SHA)]
    assert out.provenance["merge_commit"] == "named_commit"  # not placed by first parent


@pytest.mark.asyncio
async def test_an_older_build_reads_a_newer_builds_marker_without_building(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row below both builds' versions that the newer build marked: the older build,
    whose version is lower than the marker's, builds nothing either."""
    repo = demo["repo"]
    marked = {h.FOUND_NOTHING_FOR: rb.PAYLOAD_VERSION}
    repo.stored = await _stale_row(demo, v=rb.PAYLOAD_VERSION - 2, **marked)
    monkeypatch.setattr(rb, "PAYLOAD_VERSION", rb.PAYLOAD_VERSION - 1)
    monkeypatch.setattr(review_brief_build, "PAYLOAD_VERSION", rb.PAYLOAD_VERSION)
    out, notes = await _read()
    assert out.source == "precomputed" and demo["mirror"] == [] and repo.inserted == []
    assert notes == [STALE, h.BRIEF_MISSING]


DEMO_HEAD = "c3" * 20


async def _open_stale_row(demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """An open PR's brief of payload version 2, stored under (PR, head): its payload names
    no merge commit."""
    stale = await _stale_row(demo)
    payload = {**json.loads(stale["payload"]), "overlay": True, "merge_sha": ""}
    payload["head_sha"] = DEMO_HEAD
    demo["repo"].stored = {**stale, "merge_sha": DEMO_HEAD, "payload": json.dumps(payload)}
    _open_at_head(monkeypatch)
    return payload


def _open_at_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """The open PR's head as the mirror's refs/pull/N/head names it."""

    async def _head(repo: Any, org: str, ns: str, pr_number: int) -> tuple[str, str]:
        return DEMO_HEAD, ""

    monkeypatch.setattr(h, "_open_head", _head)


@pytest.mark.asyncio
async def test_an_open_prs_brief_of_an_older_version_is_rebuilt_at_its_head(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = demo["repo"]
    payload = await _open_stale_row(demo, monkeypatch)
    heads: list[str] = []

    async def _build_open(repo: Any, org: str, ns: str, **kw: Any) -> h._Served:
        heads.append(kw["head_sha"])
        return h._Served({**payload, "v": rb.PAYLOAD_VERSION}, "built")

    monkeypatch.setattr(h, "_build_open", _build_open)
    out, notes = await _read(open=True)
    assert out.source == "built" and heads == [DEMO_HEAD] and notes == []
    assert not any(c.startswith("brief:") for c in out.verdict_causes)

    # read by its number as merged, an open PR's brief is not built as a merged one
    out, notes = await _read()
    assert out.source == "precomputed" and repo.inserted == [] and demo["mirror"] == []
    assert notes == ["code.review_brief: stale_brief_served (an open PR's brief read as merged)"]


def _wire_open_build(demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """The real open build over the made-up repository: its mirror, base and changed files."""
    import server.code.app.index.gitrepo as gitrepo_mod

    async def _history_dir(cfg: Any, **kw: Any) -> tuple[str, str]:
        return cfg.git_dir, ""

    async def _merge_base(git_dir: str, a: str, b: str) -> str:
        return DEMO_PARENT

    async def _tips(git_dir: str, *refs: str) -> dict[str, str]:
        return dict.fromkeys(refs, "b" * 40)

    async def _names(git_dir: str, base: str, head: str, **kw: Any) -> list[str]:
        return list(DEMO_FACTS["files"])

    monkeypatch.setattr(h, "history_dir", _history_dir)
    monkeypatch.setattr(gitrepo_mod, "merge_base", _merge_base)
    monkeypatch.setattr(gitrepo_mod, "ref_tips", _tips)
    monkeypatch.setattr(gitrepo_mod, "diff_name_only", _names)


@pytest.mark.asyncio
async def test_an_open_read_without_a_merge_base_notes_it_and_writes_no_marker(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """An open PR's head the mirror finds no merge base for (unrelated histories) builds
    nothing and notes it: a rebuild writes no marker and is held, served with the same
    notes and no git call until the hold lapses, and a read with no stored brief answers
    with the same note and `overlay_note`."""
    import server.code.app.index.gitrepo as gitrepo_mod

    repo = demo["repo"]
    await _open_stale_row(demo, monkeypatch)
    _wire_open_build(demo, monkeypatch)

    calls: list[str] = []

    async def _no_base(git_dir: str, a: str, b: str) -> str:
        calls.append(a)
        return ""

    monkeypatch.setattr(gitrepo_mod, "merge_base", _no_base)
    out, notes = await _read(open=True)
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    assert notes == [STALE, "git_mirror: brief_missing (no_merge_base)"]
    assert repo.inserted == [] and len(calls) == 1

    clock.advance(PROBE_ERROR_TTL_S - 1)
    out, again = await _read(open=True)
    assert out.source == "precomputed" and again == notes and len(calls) == 1
    clock.advance(2)
    out, again = await _read(open=True)
    assert again == notes and len(calls) == 2 and repo.inserted == []

    repo.stored = None
    out, notes = await _read(open=True)
    assert out.source == "missing" and repo.inserted == []
    assert notes == ["git_mirror: brief_missing (no_merge_base)"]
    assert out.overlay_note == "no_merge_base"


@pytest.mark.asyncio
async def test_an_open_build_without_its_items_row_answers_unstored(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open PR with no stored brief whose items row cannot be read is built and served,
    and answers `stored: false`: nothing is kept."""
    repo = demo["repo"]
    _open_at_head(monkeypatch)

    async def _item_unread(org: str, ns: str, pr_number: int) -> dict[str, Any]:
        raise TimeoutError("items read timed out")

    _wire_open_build(demo, monkeypatch)
    monkeypatch.setattr(repo, "gh_pr_head", _item_unread, raising=False)
    out, notes = await _read(open=True)
    assert out.source == "built" and out.stored is False and repo.inserted == []
    assert notes[0].startswith("code.review_brief: pr_item_unread")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing", "note"),
    [
        ("ref_tips", "git_mirror: open_head_unread (GitError)"),
        ("merge_base", "git_mirror: merge_base_unread (GitError)"),
    ],
)
async def test_an_open_pr_whose_mirror_read_failed_is_missing_and_not_complete(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, failing: str, note: str
) -> None:
    """A failed git read of the open PR's head or merge base is not an absence: no brief,
    `error`, and `degraded` names the read."""
    import server.code.app.index.gitrepo as gitrepo_mod

    async def _broken(*a: Any, **kw: Any) -> Any:
        raise gitrepo_mod.GitError("bad pack", 128)

    _wire_open_build(demo, monkeypatch)
    if failing == "merge_base":
        _open_at_head(monkeypatch)
    monkeypatch.setattr(gitrepo_mod, failing, _broken)
    out, notes = await _read(open=True)
    assert out.source == "missing" and out.complete is False and out.overlay_note == "error"
    assert notes == [note] and demo["repo"].inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tip_read", ["absent", "failed"])
async def test_an_open_build_reads_the_branch_tip_before_the_merge_base(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tip_read: str
) -> None:
    """A mirror without the branch has no base to read, which git is not asked for: no
    brief, `no_merge_base`, noted so a rebuild is held. A tip read that fails is noted as
    a failed read."""
    import server.code.app.index.gitrepo as gitrepo_mod

    async def _tip(git_dir: str, branch: str) -> str:
        if tip_read == "failed":
            raise gitrepo_mod.GitError("bad pack", 128)
        return ""

    async def _merge_base(*a: Any) -> str:
        raise AssertionError("no tip to read a merge base against")

    _wire_open_build(demo, monkeypatch)
    _open_at_head(monkeypatch)
    monkeypatch.setattr(gitrepo_mod, "branch_tip", _tip)
    monkeypatch.setattr(gitrepo_mod, "merge_base", _merge_base)
    out, notes = await _read(open=True)
    absent = tip_read == "absent"
    assert out.source == "missing" and out.complete is False
    assert out.overlay_note == ("no_merge_base" if absent else "error")
    assert notes == [
        "git_mirror: brief_missing (no_merge_base)"
        if absent
        else "git_mirror: branch_tip_unread (GitError)"
    ]


@pytest.mark.asyncio
async def test_an_open_rebuild_through_the_open_build_is_stored_under_its_head(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = demo["repo"]
    await _open_stale_row(demo, monkeypatch)
    stale = repo.stored

    async def _item(org: str, ns: str, pr_number: int) -> dict[str, Any]:
        return {"title": "Greet by first name", "author": "ada"}

    _wire_open_build(demo, monkeypatch)
    monkeypatch.setattr(repo, "gh_pr_head", _item, raising=False)
    out, notes = await _read(open=True)
    assert out.source == "built" and out.stored is True and notes == []
    [(_table, [row])] = repo.inserted
    assert (row["pr_number"], row["merge_sha"]) == (42, DEMO_HEAD)
    assert json.loads(row["payload"])["v"] == rb.PAYLOAD_VERSION

    # an items row that cannot be read leaves the build unstored: no marker, and the next
    # read in this server process serves it without a build
    repo.stored = stale
    repo.inserted.clear()

    async def _item_unread(org: str, ns: str, pr_number: int) -> dict[str, Any]:
        raise TimeoutError("items read timed out")

    monkeypatch.setattr(repo, "gh_pr_head", _item_unread, raising=False)
    out, notes = await _read(open=True)
    assert out.source == "precomputed" and out.stored is False and "brief:v2" in out.verdict_causes
    assert notes[0] == STALE and notes[1].startswith("code.review_brief: pr_item_unread")
    assert repo.inserted == []
    out, again = await _read(open=True)
    assert out.source == "precomputed" and repo.inserted == [] and again == notes


@pytest.mark.asyncio
async def test_a_brief_stored_by_a_newer_build_is_served_as_it_is(demo: dict[str, Any]) -> None:
    """During a rolling upgrade the older build never rebuilds what the newer one stored."""
    repo = demo["repo"]
    stale = await _stale_row(demo)
    newer = {**json.loads(stale["payload"]), "v": rb.PAYLOAD_VERSION + 1}
    repo.stored = {**stale, "payload": json.dumps(newer)}
    out, notes = await _read()
    assert out.source == "precomputed" and notes == [] and repo.inserted == []
    assert not any(c.startswith("brief:") for c in out.verdict_causes)


# ---- the ledger path is byte-identical to the base brief ---------------------


@pytest.mark.asyncio
async def test_ledger_backed_build_carries_no_provenance_and_serialises_as_before() -> None:
    payload = await review_brief_build.build_brief(
        rb.BriefInputs(
            org=ORG,
            ns=NS,
            pr_number=117354,
            merge_sha=SHA,
            title="t",
            changed_paths=[],
            diff=DIFF,
            diff_unread=False,
            parent_sha=PARENT,
            indexed_commit=SHA,
            path_prefixes=("src/",),
        ),
        call=_Calls(),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    assert "provenance" not in payload and "stored" not in payload
    out = CodeReviewBriefOutput(pr_number=1, merge_sha=SHA, source="built")
    assert out.ledger == "" and out.provenance == {} and out.stored is False
    assert CodeReviewBriefInput(pr_number=1).store is True
    assert h._ledger_of("built", {}) == "present" and h._ledger_of("precomputed", {}) == ""
    assert h._ledger_of("precomputed", {"ledger": "absent"}) == "absent"
    assert h._ledger_of("missing", {}) == ""


def test_sdk_body_is_unchanged_unless_store_is_false() -> None:
    from sdk.python.loom.code import CodeClient

    posted: list[tuple[str, dict[str, Any]]] = []

    class _Transport:
        async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
            posted.append((path, body))
            return {}

    class _Agent:
        transport = _Transport()

    client = CodeClient(_Agent())  # type: ignore[arg-type]
    asyncio.run(client.review_brief(74989, tier="full"))
    assert posted[-1] == (
        "/v1/code.review_brief",
        {"pr_number": 74989, "tier": "full", "sections": []},
    )
    asyncio.run(client.review_brief(74989, store=False))
    assert posted[-1][1] == {
        "pr_number": 74989,
        "tier": "standard",
        "sections": [],
        "store": False,
    }


@pytest.mark.asyncio
async def test_a_rebuild_waits_while_placement_is_held_back(demo: dict[str, Any]) -> None:
    """While `code.impact` places no line in the namespace (its rows are not the running
    parser's), a read of an older brief serves it with no build and no marker; the first
    read once placement runs builds it and stores it in its place."""
    from server.code.app.symbol import impact

    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    builds = len(demo["mirror"])
    impact._SYMBOL_STAGE_CACHE.clear()
    repo.symbol_stamp = "an older parser"
    for _ in (1, 2):
        out, notes = await _read()
        assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
        assert notes == [f"code.review_brief: stale_brief_served ({h.PLACEMENT_PENDING})"]
        assert repo.inserted == [] and len(demo["mirror"]) == builds
    impact._SYMBOL_STAGE_CACHE.clear()
    repo.symbol_stamp = stage_stamps()["symbol"]
    out, _ = await _read()
    assert "brief:v2" not in out.verdict_causes
    [(_table, [row])] = repo.inserted
    assert json.loads(row["payload"])["v"] == rb.PAYLOAD_VERSION


@pytest.mark.asyncio
async def test_a_rebuild_waits_for_the_heal_to_pass_the_files_of_the_pr(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """While the ingest re-extracts onto the running stamps, an older brief is rebuilt once
    the heal passed the files it lists, whatever the rest of the namespace holds; before
    that it is served with no build and no marker. A build that finds a file it does not
    list held back (`placement_pending`) is not stored and marks nothing either, and the
    brief is not built again for five minutes."""
    from server.code.app.symbol import impact

    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    builds = len(demo["mirror"])
    repo.symbol_stamp = "an older parser"
    heal = {"target": extractor_stamp(), "stages": ["symbol"], "languages": ["python"]}
    repo.stamp_detail = json.dumps({**heal, "through": "greeter/a.py"})
    impact._SYMBOL_STAGE_CACHE.clear()
    out, notes = await _read()
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    assert notes == [f"code.review_brief: stale_brief_served ({h.PLACEMENT_PENDING})"]
    assert repo.inserted == [] and len(demo["mirror"]) == builds

    async def held(op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await _demo_calls(op, body)
        if op == "code.impact":
            out["causes"] = ["unmapped_changes", "placement_pending"]
            out["epistemic"] = "lower_bound"
        return out

    repo.stamp_detail = json.dumps({**heal, "through": "greeter/core.py"})
    impact._SYMBOL_STAGE_CACHE.clear()
    with monkeypatch.context() as m:
        m.setattr(h, "call_code_op", held)
        out, notes = await _read()
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    assert notes[0] == f"code.review_brief: stale_brief_served ({h.PLACEMENT_PENDING})"
    assert repo.inserted == [] and len(demo["mirror"]) > builds
    # a read a second before the hold lapses builds nothing and starts no git call or
    # placement read; one after it builds
    builds = len(demo["mirror"])
    clock.advance(STAGE_READ_TTL_S - 1)
    with monkeypatch.context() as m:
        calls = _probe_mirror_and_placement(m)
        out, notes = await _read()
    assert notes == [f"code.review_brief: stale_brief_served ({h.PLACEMENT_PENDING})"]
    assert repo.inserted == [] and len(demo["mirror"]) == builds and calls == []
    clock.advance(2)
    out, _ = await _read()
    assert "brief:v2" not in out.verdict_causes
    [(_table, [row])] = repo.inserted
    assert json.loads(row["payload"])["v"] == rb.PAYLOAD_VERSION


def test_a_stored_brief_names_its_paths_only_when_it_lists_them_all() -> None:
    """The paths a rebuild holds on: every row the brief lists, or None (the namespace
    decides) when it lists none, lists the first of `rows_total`, or is of payload
    version 1, whose list was impact's and may stop at its seed files."""

    def brief(n: int, total: int = 0, v: int = 2) -> dict[str, Any]:
        rows = [{"path": f"lib/m{k}.py", "class": "src"} for k in range(n)]
        paths = {"rows": rows, **({"rows_total": total} if total else {})}
        return {"v": v, "sections": {"paths": paths}}

    assert h._brief_paths(brief(2)) == ["lib/m0.py", "lib/m1.py"]
    assert h._brief_paths(brief(2, total=2)) == ["lib/m0.py", "lib/m1.py"]
    assert h._brief_paths(brief(2, total=3)) is None
    assert h._brief_paths(brief(0)) is None
    assert h._brief_paths({"v": 2}) is None
    assert h._brief_paths(brief(rb.SEED_FILES - 1, v=1)) is not None
    assert h._brief_paths(brief(rb.SEED_FILES, v=1)) is None


@pytest.mark.asyncio
async def test_a_brief_that_lists_part_of_its_paths_waits_for_the_namespace(
    demo: dict[str, Any],
) -> None:
    """A stored brief that lists only the first of its changed paths says nothing of the
    rest: its rebuild waits until the namespace converges, though the heal passed every
    path it lists, and builds nothing meanwhile."""
    from server.code.app.symbol import impact

    repo = demo["repo"]
    stale = await _stale_row(demo)
    payload = json.loads(stale["payload"])
    payload["sections"]["paths"]["rows_total"] = 500
    repo.stored = {**stale, "payload": json.dumps(payload)}
    builds = len(demo["mirror"])
    repo.symbol_stamp = "an older parser"
    heal = {"target": extractor_stamp(), "stages": ["symbol"], "languages": ["python"]}
    repo.stamp_detail = json.dumps({**heal, "through": "greeter/zz.py"})
    impact._SYMBOL_STAGE_CACHE.clear()
    out, notes = await _read()
    assert notes == [f"code.review_brief: stale_brief_served ({h.PLACEMENT_PENDING})"]
    assert repo.inserted == [] and len(demo["mirror"]) == builds


@pytest.mark.asyncio
async def test_a_rebuild_with_re_extraction_off_builds_and_stores(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `code_extractor_rechunk_enabled` off the rows never change, so an older parser's
    rows hold nothing back: the read builds the brief and stores it."""
    from server.code.app.symbol import impact

    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    impact._SYMBOL_STAGE_CACHE.clear()
    repo.symbol_stamp = "an older parser"
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", False)
    out, _ = await _read()
    assert "brief:v2" not in out.verdict_causes
    [(_table, [row])] = repo.inserted
    assert json.loads(row["payload"])["v"] == rb.PAYLOAD_VERSION


@pytest.mark.asyncio
async def test_a_rebuild_waits_while_the_stage_state_cannot_be_read(
    demo: dict[str, Any],
) -> None:
    """An unreadable stage state holds placement back too: the stored brief is served with
    the read's note and no build or marker."""
    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    builds = len(demo["mirror"])

    async def _down(org: str, ns: str) -> dict[str, Any]:
        raise TimeoutError("state read timed out")

    repo.all_state = _down
    out, notes = await _read()
    assert out.source == "precomputed" and "brief:v2" in out.verdict_causes
    assert notes == [
        "code_index: symbol_stage_unread (TimeoutError)",
        f"code.review_brief: stale_brief_served ({h.PLACEMENT_PENDING})",
    ]
    assert repo.inserted == [] and len(demo["mirror"]) == builds


@pytest.mark.asyncio
async def test_a_brief_with_history_at_merge_is_built_from_the_ledger_and_never_stored(
    demo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored row is neither served nor replaced: the build reads each function's record
    as it stood before the ledger's merge time, and the history section says so."""
    from datetime import datetime

    from server.core.errors import ValidationError

    repo = demo["repo"]
    repo.stored = await _stale_row(demo)
    bounds: list[str] = []

    async def _calls(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "code.symbol_history":
            bounds.append(body["before"])
        return await _demo_calls(op, body)

    async def _ledger(org: str, ns: str, **kw: Any) -> dict[str, Any]:
        return {**DEMO_FACTS, "merge_sha": DEMO_SHA, "merged_at": datetime(2026, 9, 1, 12)}

    monkeypatch.setattr(h, "call_code_op", _calls)
    monkeypatch.setattr(repo, "pr_merge_facts", _ledger)
    repo.reads.clear()
    out, _ = await _read(history_at_merge=True)
    assert out.source == "built" and not out.stored and repo.inserted == [] and repo.reads == []
    assert bounds == ["2026-09-01T12:00:00Z"]
    assert out.sections["history"]["before"] == "2026-09-01T12:00:00Z"

    async def _no_row(org: str, ns: str, **kw: Any) -> None:
        return None

    # the history before the merge is read from the ledger: no row, no brief from the mirror
    monkeypatch.setattr(repo, "pr_merge_facts", _no_row)
    demo["mirror"].clear()
    with pytest.raises(ValidationError) as ei:
        await _read(history_at_merge=True)
    assert ei.value.to_detail()["code"] == "NOT_IN_LEDGER" and demo["mirror"] == []
    with pytest.raises(ValidationError, match="not with open"):
        await _read(history_at_merge=True, open=True)
