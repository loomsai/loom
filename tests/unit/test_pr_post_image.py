"""An open PR's post-image sent by its caller (`pr_files` / `pr_diff`): the
overlay parses it with no git read, so a Loom without a mirror (still cloning it,
or LOOM_GIT_HISTORY=none) answers the PR-aware reads; one the caller sent nothing to
says so."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from server.code.api.models_symbol import CodeCallersInput, CodeImpactInput
from server.code.app.index import commit_coverage, gitrepo, history_bound
from server.code.app.index import pr_overlay as po
from server.code.app.index import review_brief as rb
from server.code.app.index.mirrors import NO_GIT_HISTORY
from server.observability import degradations
from server.settings import settings
from tests.unit.code_fixtures import repo_config

PATH = "src/Storages/MergeTreeData.cpp"
POST = """\
namespace DB
{
void MergeTreeData::checkPartsLimit(size_t n)
{
    if (n > 100)
        throw Exception("too many parts");
}

void MergeTreeData::loadDataParts()
{
    size_t n = countParts();
    checkPartsLimit(n);
}
}
"""
DIFF = f"""\
diff --git a/{PATH} b/{PATH}
--- a/{PATH}
+++ b/{PATH}
@@ -2,0 +3,6 @@
+void MergeTreeData::checkPartsLimit(size_t n)
@@ -6,0 +13 @@
+    checkPartsLimit(n);
diff --git a/src/Old.cpp b/src/Old.cpp
deleted file mode 100644
--- a/src/Old.cpp
+++ /dev/null
@@ -1 +0,0 @@
-int old() {{ return 1; }}
"""


class _Repo:
    """The master index's name table: `loadDataParts` and `countParts` exist,
    `checkPartsLimit` does not."""

    async def name_candidates(
        self, org: str, ns: str, names: list[str]
    ) -> dict[str, list[tuple[str, str, str]]]:
        table = {
            "loadDataParts": [("id-load", "DB::MergeTreeData::loadDataParts", "method")],
            "countParts": [("id-count", "DB::MergeTreeData::countParts", "method")],
        }
        return {n: table[n] for n in names if n in table}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return ""  # nothing indexed: a pull head the mirror has is read

    async def state_generation(self, org: str, ns: str) -> int:
        return 1


@pytest.fixture(autouse=True)
def _no_git(monkeypatch: pytest.MonkeyPatch) -> None:
    po.reset_cache_for_tests()

    async def refuse(*a: Any, **kw: Any) -> Any:
        raise AssertionError("a posted post-image must not read git")

    for name in ("run", "show_file", "ref_tips", "merge_base", "diff_name_only"):
        monkeypatch.setattr(gitrepo, name, refuse)
    # an entry with no remote: the mirror is not on this host, and no read may clone it
    cfg = repo_config(org="acme", namespace="code-ch", git_dir="/no/mirror", git_branch="master")
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: cfg)


def _img(**kw: Any) -> po.PostImage:
    return po.PostImage(pr_number=7, files={PATH: POST}, diff=DIFF, **kw)


def test_the_posted_overlay_finds_the_added_function_and_its_new_caller() -> None:
    ov = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", _img()))
    assert ov.ok and not ov.reason
    assert ov.head_sha.startswith(po.POSTED_PREFIX)
    assert [s.name for s in ov.added] == ["checkPartsLimit"]
    statuses = {s.name: s.status for s in ov.symbols}
    assert statuses["loadDataParts"] == "modified"
    edge = next(e for e in ov.edges if e.to_qualified_name.endswith("checkPartsLimit"))
    assert edge.from_qualified_name.endswith("loadDataParts")
    assert "src/Old.cpp" in ov.changed_paths  # a deletion, named by the diff only


def test_the_callers_head_sha_labels_the_answer() -> None:
    ov = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", _img(head_sha="ab" * 20)))
    assert ov.disclosure()["overlay_head_sha"] == "ab" * 20


def test_the_post_image_is_the_requests_for_nested_reads() -> None:
    seen: list[Any] = []

    @po.reads_post_image
    async def inner(inp: Any) -> None:
        seen.append(po.posted(7))

    @po.reads_post_image
    async def outer(inp: Any) -> None:
        seen.append(po.posted(7))
        await inner(CodeImpactInput(pr_number=7))  # no post-image of its own

    asyncio.run(outer(CodeCallersInput(name="x", pr_number=7, pr_files={PATH: POST})))
    assert seen[0] is not None and seen[1] is seen[0]
    assert po.posted(7) is None  # gone after the request
    assert po.posted(8) is None


def test_overlay_for_namespace_reads_the_post_image_without_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "git_history", "none")

    @po.reads_post_image
    async def read(inp: Any) -> po.PrOverlay:
        return await po.overlay_for_namespace(_Repo(), "acme", "code-ch", 7)

    sent = asyncio.run(read(CodeImpactInput(pr_number=7, pr_files={PATH: POST}, pr_diff=DIFF)))
    assert sent.ok and [s.name for s in sent.added] == ["checkPartsLimit"]
    nothing = asyncio.run(read(CodeImpactInput(pr_number=7)))
    assert not nothing.ok and nothing.reason == NO_GIT_HISTORY


def test_a_repeated_post_image_parses_once(monkeypatch: pytest.MonkeyPatch) -> None:
    first = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", _img()))
    assert asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", _img())) is first
    changed = po.PostImage(pr_number=7, files={PATH: POST + "\n// pushed\n"}, diff=DIFF)
    assert asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", changed)) is not first


def test_diff_paths_names_both_sides() -> None:
    assert po.diff_paths(DIFF) == [PATH, "src/Old.cpp"]


@pytest.mark.parametrize(
    "kw",
    [
        {"pr_files": {PATH: POST}},
        {"pr_number": 7, "pr_files": {"../etc/passwd": "x"}},
        {"pr_number": 7, "pr_files": {"/abs.cpp": "x"}},
        {"pr_number": 7, "pr_files": {f"f{i}.cpp": "" for i in range(51)}},
    ],
)
def test_the_post_image_input_is_checked(kw: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        CodeImpactInput(**kw)


# A file the ingest does not parse for its size (`code_ingest_max_file_bytes`), in a
# language other than the PR's other file.
BIG = "tools/settings_table.py"
BIG_TEXT = "def first():\n    return 1\n" + "".join(f"S{i} = {i}\n" for i in range(200))
BIG_DIFF = f"""\
diff --git a/{BIG} b/{BIG}
--- a/{BIG}
+++ b/{BIG}
@@ -3,0 +4 @@
+S1 = 1
"""
OVER_CAP = "1 changed file(s) over code_ingest_max_file_bytes, not parsed"


def test_a_file_over_the_ingest_cap_is_accepted_and_left_unparsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The input takes a file of any size; the overlay parses the others, counts it in the
    note, and leaves it out of `parsed`, so the lines it adds are not placed."""
    CodeImpactInput(pr_number=7, pr_files={BIG: "x" * 1_000_001})
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", len(BIG_TEXT) - 1)
    img = po.PostImage(pr_number=7, files={PATH: POST, BIG: BIG_TEXT}, diff=DIFF + BIG_DIFF)
    ov = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", img))
    assert ov.ok and ov.parsed == [PATH] and [s.name for s in ov.added] == ["checkPartsLimit"]
    assert ov.disclosure()["overlay_note"] == OVER_CAP
    assert not po.note_may_change(ov.note)  # the same file is over the cap again
    assert "overlay:partial" in rb.brief_verdict({}, overlay_note=ov.note)[1]
    # the cap counts bytes, as the ingest does: a text within it in characters is over it
    wide = BIG_TEXT.replace("S1 ", "Σ1 ")
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", len(wide))
    img_wide = po.PostImage(pr_number=7, files={PATH: POST, BIG: wide}, diff=DIFF + BIG_DIFF)
    ov = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", img_wide))
    assert ov.parsed == [PATH] and ov.note == OVER_CAP
    # nothing else parsed: the note is written on the early return
    alone = po.PostImage(pr_number=7, files={BIG: wide}, diff=BIG_DIFF)
    ov = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", alone))
    assert ov.ok and ov.parsed == [] and ov.note == OVER_CAP
    po.reset_cache_for_tests()
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 0)  # 0 = no cap
    ov = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", img))
    assert sorted(ov.parsed) == sorted([PATH, BIG]) and ov.note == ""


def test_impact_reads_an_over_cap_files_new_side_as_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lines an over-cap file adds are placed nowhere: `impact._new_side` names it
    unread, which keeps a brief `new_side_unread`."""
    from server.code.app.symbol import impact
    from server.code.app.symbol.diff import _parse_unified_diff_full

    class _Rows:
        async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", len(BIG_TEXT) - 1)
    img = po.PostImage(pr_number=7, files={PATH: POST, BIG: BIG_TEXT}, diff=DIFF + BIG_DIFF)
    ov = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", img))
    changes = _parse_unified_diff_full(DIFF + BIG_DIFF)[2]
    side, unread, failed = asyncio.run(
        impact._new_side(_Rows(), "acme", "code-ch", changes, [], ov, "")  # type: ignore[arg-type]
    )
    assert unread == [BIG] and not failed and side is not None and PATH in side


def test_an_over_cap_file_with_no_placed_lines_adds_no_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file over the cap beside a small source change whose new side no brief places: a
    lockfile, a test, a file in a language the call graph is not built for, a source file
    the PR only deletes lines from, or one sent without a hunk. It leaves the note empty and
    the brief free to settle."""
    text = "".join(f'name = "pkg{i}"\n' for i in range(200))
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", len(text) - 1)
    for big, hunk in (
        ("uv.lock", "@@ -1,0 +2 @@\n+x\n"),
        ("tests/data/test_big_case.py", "@@ -1,0 +2 @@\n+x\n"),
        ("web/src/app.ts", "@@ -1,0 +2 @@\n+export function f() {}\n"),
        (BIG, "@@ -5,2 +4,0 @@\n-x\n-y\n"),
        (BIG, "@@ -2,4 +2,3 @@\n a\n-x\n b\n c\n"),  # deletion only, with context
        (BIG, ""),
    ):
        po.reset_cache_for_tests()
        big_diff = f"diff --git a/{big} b/{big}\n--- a/{big}\n+++ b/{big}\n{hunk}" if hunk else ""
        img = po.PostImage(pr_number=7, files={PATH: POST, big: text}, diff=DIFF + big_diff)
        ov = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", img))
        assert ov.ok and ov.parsed == [PATH] and ov.note == "", (big, hunk)


@pytest.mark.parametrize(
    "hunk",
    [
        "@@ -5 +5 @@\n-\f\n+x\n",  # a form feed is no line end
        "@@ -5 +5 @@\n-old\n\\ No newline at end of file\n+new\n",
        "@@ -1,2 +1,3 @@\n a\n+++ c\n b\n",  # an added line that starts with `++`
    ],
)
def test_an_over_cap_source_file_the_diff_adds_lines_to_is_counted(
    monkeypatch: pytest.MonkeyPatch, hunk: str
) -> None:
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", len(BIG_TEXT) - 1)
    big_diff = f"diff --git a/{BIG} b/{BIG}\n--- a/{BIG}\n+++ b/{BIG}\n{hunk}"
    img = po.PostImage(pr_number=7, files={PATH: POST, BIG: BIG_TEXT}, diff=DIFF + big_diff)
    ov = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", img))
    assert ov.parsed == [PATH] and ov.note == OVER_CAP


def test_a_mirror_file_over_the_ingest_cap_is_counted_and_left_unparsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def tips(*a: Any) -> tuple[str, str, str]:
        return "a" * 40, "c" * 40, ""

    async def base(*a: Any) -> str:
        return "b" * 40

    async def diff(*a: Any, **kw: Any) -> str:
        return DIFF + BIG_DIFF

    async def names(*a: Any) -> list[str]:
        return [PATH, BIG]

    caps: list[int] = []

    async def show(git_dir: str, sha: str, path: str, max_bytes: int = 0) -> bytes:
        caps.append(max_bytes)
        if path == BIG:
            raise gitrepo.BlobTooLarge(path, max_bytes + 1, "d" * 40, max_bytes, b"def")
        return POST.encode()

    for name, fake in (("merge_base", base), ("run", diff), ("diff_name_only", names)):
        monkeypatch.setattr(gitrepo, name, fake)
    monkeypatch.setattr(gitrepo, "show_file", show)
    monkeypatch.setattr(history_bound, "pull_tips", tips)
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 4096)
    ov = asyncio.run(
        po.load_pr_overlay(_Repo(), "acme", "code-ch", git_dir="/g", pr_number=7, branch="master")
    )
    assert ov.ok and ov.parsed == [PATH] and ov.note == OVER_CAP
    assert caps == [4096, 4096]


def test_a_mirror_without_the_branch_has_no_merge_base_and_no_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def tips(*a: Any) -> tuple[str, str, str]:
        return "a" * 40, "", ""  # the pull head, and no branch tip

    async def base(*a: Any) -> str:
        raise AssertionError("no branch to read a merge base against")

    async def generation(*a: Any) -> int:
        raise AssertionError("nothing to cache, so no store read")

    monkeypatch.setattr(history_bound, "pull_tips", tips)
    monkeypatch.setattr(gitrepo, "merge_base", base)
    monkeypatch.setattr(po, "_state_generation", generation)

    async def load() -> tuple[po.PrOverlay, list[str]]:
        degradations.begin()
        ov = await po.load_pr_overlay(
            _Repo(), "acme", "code-ch", git_dir="/g", pr_number=7, branch="master"
        )
        return ov, degradations.current()

    ov, notes = asyncio.run(load())
    assert ov.reason == po.NO_MERGE_BASE and notes == [] and ov.head_sha == "a" * 40


@pytest.mark.parametrize("failing", ["merge_base", "run", "diff_name_only"])
def test_a_failed_read_of_the_mirror_is_degraded_and_never_kept(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    calls: list[str] = []

    async def tips(*a: Any) -> tuple[str, str, str]:
        return "a" * 40, "c" * 40, ""

    async def base(*a: Any) -> str:
        return "b" * 40

    async def diff(*a: Any, **kw: Any) -> str:
        calls.append("run")
        return DIFF

    async def names(*a: Any) -> list[str]:
        calls.append("diff_name_only")
        return [PATH]

    async def broken(*a: Any, **kw: Any) -> Any:
        calls.append(failing)
        raise gitrepo.GitError("bad pack", returncode=128)

    async def show(git_dir: str, sha: str, path: str, max_bytes: int = 0) -> bytes:
        return POST.encode()

    for name, fake in (("merge_base", base), ("run", diff), ("diff_name_only", names)):
        monkeypatch.setattr(gitrepo, name, fake)
    monkeypatch.setattr(gitrepo, failing, broken)
    monkeypatch.setattr(gitrepo, "show_file", show)
    monkeypatch.setattr(history_bound, "pull_tips", tips)

    async def load() -> tuple[po.PrOverlay, list[str]]:
        degradations.begin()
        ov = await po.load_pr_overlay(
            _Repo(), "acme", "code-ch", git_dir="/g", pr_number=7, branch="master"
        )
        return ov, degradations.current()

    effect = {
        "merge_base": "merge_base_unread",
        "run": "overlay_diff_unread",
        "diff_name_only": "overlay_paths_unread",
    }[failing]
    for _ in range(2):
        ov, notes = asyncio.run(load())
        # an overlay that is off names the failure, not an absence
        assert ov.ok is (failing == "diff_name_only")
        assert ov.ok or ov.reason == po.LOAD_FAILED
        assert notes == [f"git_mirror: {effect} (GitError)"]
    assert calls.count(failing) == 2  # the second load reads the mirror again


# ---- code.review_brief, open PR ------------------------------------------------


class _BriefRepo:
    def __init__(self) -> None:
        self.inserted: list[Any] = []

    async def review_brief(self, *a: Any, **kw: Any) -> None:
        return None

    async def gh_pr_head(self, *a: Any) -> dict[str, str]:
        return {"title": "Limit parts", "author": "someone"}

    async def insert_rows(self, table: str, rows: list[Any]) -> None:
        self.inserted.append((table, rows))


@pytest.mark.parametrize("history", ["local", "none"])
def test_an_open_brief_builds_from_the_post_image_and_is_never_stored(
    monkeypatch: pytest.MonkeyPatch, history: str
) -> None:
    from server.code.api.models_review import CodeReviewBriefInput
    from server.code.app import review_brief as h
    from server.code.app.index import review_brief_build

    monkeypatch.setattr(settings, "git_history", history)
    monkeypatch.setattr(h, "require_code_intel", lambda: None)
    monkeypatch.setattr(h, "resolve_code_identity", lambda o, n: ("acme", "code-ch"))
    monkeypatch.setattr(h, "schedule_code_trace", lambda **kw: None)
    monkeypatch.setattr(h, "set_code_span_attributes", lambda **kw: None)
    repo = _BriefRepo()
    monkeypatch.setattr(h, "CodeRepo", lambda: repo)
    built: list[dict[str, Any]] = []

    async def build_for_open(repo: Any, org: str, ns: str, **kw: Any) -> dict[str, Any]:
        built.append(kw)
        return {
            "pr_number": kw["pr_number"],
            "overlay": True,
            "head_sha": kw["head_sha"],
            "overlay_note": "1 changed file(s) whose parse ran past its limits",
        }

    monkeypatch.setattr(review_brief_build, "build_for_open", build_for_open)
    out = asyncio.run(
        h.handle_code_review_brief(
            CodeReviewBriefInput(
                pr_number=7,
                open=True,
                pr_files={PATH: POST},
                pr_diff=DIFF,
                pr_head_sha="cd" * 20,
                pr_base_sha="ef" * 20,
            )
        )
    )
    [kw] = built
    assert kw["diff"] == DIFF and kw["base_sha"] == "ef" * 20 and kw["head_sha"] == "cd" * 20
    assert kw["changed_paths"] == [PATH, "src/Old.cpp"]
    assert kw["store"] is False and out.stored is False
    assert out.overlay is True and out.overlay_head_sha == "cd" * 20
    assert out.overlay_note == "1 changed file(s) whose parse ran past its limits"


@pytest.mark.parametrize(
    ("history", "gap"),
    [
        ("local", "no_git_mirror: acme/code-ch names no remote to clone"),
        ("none", NO_GIT_HISTORY),
    ],
)
def test_an_open_brief_of_a_post_image_reads_no_drift_without_the_mirror_and_says_why(
    monkeypatch: pytest.MonkeyPatch, history: str, gap: str
) -> None:
    """The brief is built from what the caller sent. Whether its files drifted from the
    commit the index rows are at is read on the mirror: a host without it starts no git
    for that, names the gap, and the brief holds the read as one not made."""
    from server.code.api.models_review import CodeReviewBriefInput
    from server.code.app import review_brief as h
    from server.code.app.index import review_brief_build
    from server.observability import degradations

    class _Indexed(_BriefRepo):
        async def get_state(self, org: str, ns: str, key: str) -> str:
            return "ab" * 20

    built: list[Any] = []

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        built.append(inp)
        return {"pr_number": inp.pr_number, "sections": {}}

    monkeypatch.setattr(settings, "git_history", history)
    monkeypatch.setattr(h, "require_code_intel", lambda: None)
    monkeypatch.setattr(h, "resolve_code_identity", lambda o, n: ("acme", "code-ch"))
    monkeypatch.setattr(h, "schedule_code_trace", lambda **kw: None)
    monkeypatch.setattr(h, "set_code_span_attributes", lambda **kw: None)
    monkeypatch.setattr(h, "CodeRepo", _Indexed)
    monkeypatch.setattr(review_brief_build, "build_brief", build_brief)
    degradations.begin()
    out = asyncio.run(
        h.handle_code_review_brief(
            CodeReviewBriefInput(pr_number=7, open=True, pr_files={PATH: POST}, pr_diff=DIFF)
        )
    )
    [inp] = built
    assert out.source == "built" and out.stored is False and out.overlay is True
    assert inp.diff == DIFF and inp.drift_failed == f"git_ls_tree:{gap.split(':', 1)[0]}"
    assert degradations.current() == [f"git_mirror: drift_unread ({gap})"]


def test_an_overlay_off_for_want_of_history_reads_as_off_not_partial() -> None:
    """A host that keeps no mirrors names `no_git_history`, one whose mirror is not here
    `no_git_mirror`: either is why the overlay was off, which a later read may change."""
    for note in (NO_GIT_HISTORY, "no_git_mirror: cloning acme/code-ch"):
        assert po.overlay_off(note) and po.note_may_change(note)
        _, causes = rb.brief_verdict({}, overlay_note=note)
        assert f"overlay:{note.split(':', 1)[0]}" in causes


def test_an_open_brief_without_history_or_a_post_image_says_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_review import CodeReviewBriefInput
    from server.code.app import review_brief as h

    monkeypatch.setattr(settings, "git_history", "none")
    monkeypatch.setattr(h, "require_code_intel", lambda: None)
    monkeypatch.setattr(h, "resolve_code_identity", lambda o, n: ("acme", "code-ch"))
    monkeypatch.setattr(h, "schedule_code_trace", lambda **kw: None)
    monkeypatch.setattr(h, "set_code_span_attributes", lambda **kw: None)
    monkeypatch.setattr(h, "CodeRepo", _BriefRepo)
    out = asyncio.run(h.handle_code_review_brief(CodeReviewBriefInput(pr_number=7, open=True)))
    assert out.source == "missing" and out.overlay_note == NO_GIT_HISTORY


def test_an_open_brief_of_a_post_image_without_a_repo_entry_says_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_review import CodeReviewBriefInput
    from server.code.app import review_brief as h
    from server.code.domain.index import repos

    monkeypatch.setattr(h, "require_code_intel", lambda: None)
    monkeypatch.setattr(h, "resolve_code_identity", lambda o, n: ("acme", "code-ch"))
    monkeypatch.setattr(h, "schedule_code_trace", lambda **kw: None)
    monkeypatch.setattr(h, "set_code_span_attributes", lambda **kw: None)
    monkeypatch.setattr(h, "CodeRepo", _BriefRepo)
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: None)
    out = asyncio.run(
        h.handle_code_review_brief(
            CodeReviewBriefInput(pr_number=7, open=True, pr_files={PATH: POST}, pr_diff=DIFF)
        )
    )
    assert out.source == "missing" and out.overlay_note == po.NO_REPO


# ---- code.verify_citations -----------------------------------------------------


def test_in_pr_diff_reads_the_posted_diff() -> None:
    from server.code.app.citations import _posted_pr_leg
    from server.code.domain.index import citations as cit

    inside = cit.Citation(kind="location", text=f"{PATH}:13", path=PATH, start_line=13, end_line=13)
    outside = cit.Citation(
        kind="location", text=f"{PATH}:30", path=PATH, start_line=30, end_line=30
    )
    pr = _posted_pr_leg(_img(), [inside, outside])
    assert pr["source"] == "posted" and pr["files_in_diff"] == 2
    assert inside.in_pr_diff == "true" and outside.in_pr_diff == "false"


# ---- freshness on a replica ----------------------------------------------------


def test_a_host_without_the_mirror_reports_the_published_lags() -> None:
    import json
    from datetime import UTC, datetime

    from server.code.app.index_status import STATUS_SNAPSHOT_KEY, published_lags

    snap = {
        "git_head": "h1",
        "clone_head": "tip",
        "fast_tier_lag": 2,
        "compiler_tiers": [{"watermark_key": "scip_commit", "commit": "s1", "lag": 5}],
    }
    state = {STATUS_SNAPSHOT_KEY: {"value": json.dumps(snap), "updated_at": datetime.now(UTC)}}
    marks = {"git_head": "h1", "scip_commit": "s1", "scip_commit_py": ""}
    assert published_lags(state, marks, "tip") == {
        "git_head": 2,
        "scip_commit": 5,
        "scip_commit_py": -1,
    }
    # the clone moved or the head moved since the publisher counted: unknown
    assert published_lags(state, marks, "newer")["git_head"] == -1
    assert published_lags(state, {**marks, "git_head": "h2"}, "tip")["git_head"] == -1


# ---- code.blame_range ----------------------------------------------------------


def test_blame_without_history_says_there_is_no_git_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_history import CodeBlameRangeInput
    from server.code.app import blame

    monkeypatch.setattr(settings, "git_history", "none")
    monkeypatch.setattr(blame, "require_code_intel", lambda: None)
    monkeypatch.setattr(blame, "resolve_code_identity", lambda o, n: ("acme", "code-ch"))
    monkeypatch.setattr(blame, "repo_siblings", lambda o, n: (None, []))
    monkeypatch.setattr(blame, "CodeRepo", lambda: object())
    out = asyncio.run(
        blame.handle_code_blame_range(CodeBlameRangeInput(path=PATH, start_line=1, end_line=5))
    )
    dumped = out.model_dump()
    assert blame.NO_GIT_HISTORY in str(dumped)


# ---- code.index_status(commit=) ------------------------------------------------


@pytest.mark.parametrize("git_dir", ["/no/mirror", ""])
def test_coverage_of_the_indexed_commit_needs_no_git(git_dir: str) -> None:
    from server.code.app.index import commit_coverage as cc

    cc.reset()
    head = "a" * 40
    tiers = [{"label": "C++", "watermark_key": "scip_commit", "commit": head}]
    out = asyncio.run(cc.commit_coverage(git_dir, head, head, tiers))
    assert out["ready"] is True and out["commits_since"] == 0
    assert out["tiers"][0]["covered"] is True


def test_coverage_without_the_mirror_says_it_did_not_check() -> None:
    from server.code.app.index import commit_coverage as cc

    cc.reset()
    tiers = [{"label": "C++", "watermark_key": "scip_commit", "commit": "b" * 40}]
    gap = "no_git_mirror: cloning acme/code-ch"
    out = asyncio.run(cc.commit_coverage("", "a" * 40, "b" * 40, tiers, gap=gap))
    assert out["ready"] is False and out["tiers"][0]["covered"] is None
    assert out["waiting_on"] == [f"commit not checked: {gap}"]


# ---- a later push of the same PR -----------------------------------------------

OTHER = "src/Storages/StorageMergeTree.cpp"
OTHER_POST = """\
namespace DB
{
void StorageMergeTree::startup()
{
    data.loadDataParts();
}
}
"""


class _CountingRepo(_Repo):
    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    async def name_candidates(
        self, org: str, ns: str, names: list[str]
    ) -> dict[str, list[tuple[str, str, str]]]:
        self.asked.append(list(names))
        return await super().name_candidates(org, ns, names)

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "head1"


def test_a_push_that_changes_one_file_parses_that_file_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import ingest_parse

    parsed: list[str] = []
    real = ingest_parse.parse_with_outcome

    def counting(path: str, source: bytes) -> Any:
        parsed.append(path)
        return real(path, source)

    monkeypatch.setattr(ingest_parse, "parse_with_outcome", counting)
    repo = _CountingRepo()
    first = po.PostImage(pr_number=7, files={PATH: POST, OTHER: OTHER_POST}, diff="")
    ov1 = asyncio.run(po.load_posted_overlay(repo, "acme", "code-ch", first))
    assert sorted(parsed) == sorted([PATH, OTHER])
    parsed.clear()
    pushed = po.PostImage(
        pr_number=7, files={PATH: POST, OTHER: OTHER_POST + "// pushed\n"}, diff=""
    )
    ov2 = asyncio.run(po.load_posted_overlay(repo, "acme", "code-ch", pushed))
    assert parsed == [OTHER]  # PATH's symbols, names and edges came from the cache
    assert len(repo.asked) == 1  # every name was already known at this index head
    assert {(e.from_qualified_name, e.to_qualified_name) for e in ov2.edges} == {
        (e.from_qualified_name, e.to_qualified_name) for e in ov1.edges
    }
    assert [s.name for s in ov2.added] == [s.name for s in ov1.added]


def test_an_overlay_past_its_parse_time_leaves_the_rest_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_pr_overlay_parse_window_s", 1e-9)
    ov = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", _img()))
    assert ov.ok and ov.symbols == [] and ov.unreached == 1
    assert po.NOT_REACHED in ov.disclosure()["overlay_note"]
    monkeypatch.setattr(settings, "code_pr_overlay_parse_window_s", 60.0)
    later = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", _img()))
    assert later is not ov and later.symbols and later.note == ""  # not cached: finished


def test_concurrent_requests_parse_a_file_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = po._parsed_facts

    def counted(path: str, source: bytes) -> Any:
        calls.append(path)
        return real(path, source)

    monkeypatch.setattr(po, "_parsed_facts", counted)

    async def both() -> list[Any]:
        deadline = time.monotonic() + 60
        src = POST.encode()
        scope = ("acme", "code-ch")
        return await asyncio.gather(
            *(po._file_facts(scope, PATH, src, "d", deadline) for _ in range(2))
        )

    first, second = asyncio.run(both())
    assert calls == [PATH]
    assert first is not None and second is not None and first[1] is second[1]
    assert first[1].symbols


def test_a_file_whose_parse_runs_past_the_deadline_is_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_parse_timeout_s", 0.2)
    slow = b"a=(" * 30_000  # the Bash grammar parses it in tens of seconds
    sources = {PATH: POST.encode(), "src/slow.sh": slow}
    ov = po.PrOverlay(
        pr_number=7, changed_paths=list(sources), hunks={p: [(1, 1)] for p in sources}
    )

    async def read(path: str) -> bytes:
        return sources[path]

    asyncio.run(
        po._parse_post_image(
            _Repo(), "acme", "code-ch", ov, read=read, path_prefixes=(), table_at=None
        )
    )
    assert "checkPartsLimit" in {s.name for s in ov.symbols}
    assert any(e.to_qualified_name.endswith("checkPartsLimit") for e in ov.edges)
    assert ov.note == "1 changed file(s) whose parse ran past its limits" and ov.unreached == 0


def test_a_noted_overlay_is_not_kept_and_the_next_load_parses_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An overlay whose build noted a fallback (a failed name read) is served and not
    kept, so the next load parses the PR again; a whole one is kept. A head the store
    cannot place is noted, and the overlay is off with `error`, not as for a head the
    mirror lacks."""
    from server.code.app.index import history_bound
    from server.observability import degradations

    head = "a" * 40

    async def tips(*a: Any) -> tuple[str, str, str]:
        return head, "c" * 40, ""

    async def base(*a: Any) -> str:
        return "b" * 40

    async def diff(*a: Any, **kw: Any) -> str:
        return DIFF

    async def names(*a: Any) -> list[str]:
        return [PATH]

    async def show(*a: Any, **kw: Any) -> bytes:
        return POST.encode()

    for name, fake in (("merge_base", base), ("run", diff), ("diff_name_only", names)):
        monkeypatch.setattr(gitrepo, name, fake)
    monkeypatch.setattr(gitrepo, "show_file", show)
    monkeypatch.setattr(history_bound, "pull_tips", tips)

    class _Flaky(_Repo):
        reads = 0

        async def name_candidates(self, org: str, ns: str, names: list[str]) -> Any:
            type(self).reads += 1
            if type(self).reads == 1:
                raise ConnectionError("names unread")
            return await super().name_candidates(org, ns, names)

    async def load() -> tuple[po.PrOverlay, list[str]]:
        with degradations.unit():
            ov = await po.load_pr_overlay(
                _Flaky(), "acme", "code-ch", git_dir="/g", pr_number=7, branch="master"
            )
            return ov, degradations.current()

    first, notes = asyncio.run(load())
    assert first.ok and notes == ["code_index: overlay_names_unread (ConnectionError)"]
    second, notes = asyncio.run(load())
    assert second is not first and notes == [] and _Flaky.reads == 2
    third, notes = asyncio.run(load())
    assert third is second and notes == [] and _Flaky.reads == 2

    async def unplaced(*a: Any) -> Any:
        raise RuntimeError("ledger unread")

    monkeypatch.setattr(history_bound, "pull_tips", unplaced)
    ov, notes = asyncio.run(load())
    assert ov.reason == po.LOAD_FAILED
    assert notes == ["code_index: pr_head_unread (RuntimeError)"]


@pytest.mark.parametrize("step", ["collect_call_names", "extract_edges_and_misses"])
def test_a_file_whose_calls_could_not_be_extracted_is_counted_in_the_note(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Calls the extractor cannot list leave the file's edges out, and the note counts
    the file, also when its facts and edges come from the cache. The same content fails
    the same way: its symbols are whole (`parsed`), the note is one a later read does not
    change, and `degraded` does not list it."""
    from server.code.domain.extract import edges_treesitter
    from server.observability import degradations

    def boom(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("extractor bug")

    monkeypatch.setattr(edges_treesitter, step, boom)

    async def read(path: str) -> bytes:
        return POST.encode()

    async def parse() -> tuple[po.PrOverlay, list[str]]:
        ov = po.PrOverlay(pr_number=7, changed_paths=[PATH], hunks={PATH: [(1, 20)]})
        with degradations.unit():
            await po._parse_post_image(
                _Repo(), "acme", "code-ch", ov, read=read, path_prefixes=(), table_at=None
            )
            return ov, degradations.current()

    for _ in range(2):  # the second read is served from the per-file caches
        ov, notes = asyncio.run(parse())
        assert ov.parsed == [PATH] and ov.symbols and notes == []
        assert ov.note == "1 changed file(s) whose calls could not be extracted"
        assert not po.note_may_change(ov.note)
        assert ov.edges == [] or step == "collect_call_names"


def test_a_script_whose_language_parse_could_not_run_is_not_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An extensionless file in a script directory is shell when bash parses it. A parse
    that could not run there leaves the file not reached, with nothing kept, where it read
    as a file in no language with no symbols; a later read finds its function."""
    from server.code.domain.extract import bounded_parse

    script = "bin/tool"
    sources = {script: b"greet() {\n  echo hi\n}\ngreet\n"}

    async def read(path: str) -> bytes:
        return sources[path]

    def overlay() -> po.PrOverlay:
        out = po.PrOverlay(pr_number=7, changed_paths=[script], hunks={script: [(1, 4)]})
        asyncio.run(
            po._parse_post_image(
                _Repo(), "acme", "code-ch", out, read=read, path_prefixes=(), table_at=None
            )
        )
        return out

    def silent(*args: Any) -> None:
        raise bounded_parse.ParseTimeout("the parse process did not answer", ran=False)

    with monkeypatch.context() as m:
        m.setattr(bounded_parse, "_check_in_child", silent)
        stuck = overlay()
    assert (stuck.parsed, stuck.unreached) == ([], 1) and po.NOT_REACHED in stuck.note
    assert po._FILE_FACTS.get((script, po._digest(sources[script]))) is None
    later = overlay()
    assert later.parsed == [script] and [s.qualified_name for s in later.symbols] == [
        "bin.tool::greet"
    ]


def test_files_whose_parse_failed_are_kept_so_a_later_read_reaches_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Four files whose parse runs past its limits spend the parse window ahead of a fifth,
    which the first read does not reach. They fail the same way on every read, so the
    per-file cache keeps them, and the next read parses the fifth."""
    monkeypatch.setattr(settings, "code_pr_overlay_parse_window_s", 0.7)
    monkeypatch.setattr(settings, "code_parse_timeout_s", 1.0)
    real = po._parsed_facts
    slow = [f"src/A{i}.sh" for i in range(4)]
    parsed: list[str] = []

    def parse(path: str, source: bytes) -> Any:
        parsed.append(path)
        if path in slow:
            time.sleep(0.2)  # each spends 0.2 s of the window
            return None, po._Facts((), frozenset(), True, True)
        return real(path, source)

    monkeypatch.setattr(po, "_parsed_facts", parse)
    sources = {**{p: b"a=1\n" for p in slow}, PATH: POST.encode()}

    def overlay() -> po.PrOverlay:
        ov = po.PrOverlay(
            pr_number=7, changed_paths=list(sources), hunks={p: [(1, 1)] for p in sources}
        )

        async def read(path: str) -> bytes:
            return sources[path]

        asyncio.run(
            po._parse_post_image(
                _Repo(), "acme", "code-ch", ov, read=read, path_prefixes=(), table_at=None
            )
        )
        return ov

    first = overlay()
    assert PATH not in parsed and first.unreached >= 1 and po.note_may_change(first.note)
    second = overlay()
    assert second.parsed == [PATH] and second.unreached == 0
    assert second.note == "4 changed file(s) whose parse ran past its limits"
    assert not po.note_may_change(second.note)


def test_a_file_whose_parse_could_not_run_is_not_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parse process that did not answer is the machine's, not the file's: the file is
    counted as not reached, a note a later read may change, and nothing of it is kept."""
    from server.code.domain.extract import bounded_parse

    sources = {PATH: POST.encode(), "src/stuck.sh": b"echo 1\n"}
    real = bounded_parse._check_in_child

    def check(grammar: str, source: bytes, *limits: Any) -> None:
        if source == sources["src/stuck.sh"]:
            raise bounded_parse.ParseTimeout("the parse process did not answer", ran=False)
        real(grammar, source, *limits)

    monkeypatch.setattr(bounded_parse, "_check_in_child", check)
    ov = po.PrOverlay(
        pr_number=7, changed_paths=list(sources), hunks={p: [(1, 1)] for p in sources}
    )

    async def read(path: str) -> bytes:
        return sources[path]

    asyncio.run(
        po._parse_post_image(
            _Repo(), "acme", "code-ch", ov, read=read, path_prefixes=(), table_at=None
        )
    )
    assert ov.parsed == [PATH] and ov.unreached == 1
    assert po.NOT_REACHED in ov.note and po.note_may_change(ov.note)
    assert po._FILE_FACTS.get(("src/stuck.sh", po._digest(sources["src/stuck.sh"]))) is None


def test_a_file_whose_parse_raised_is_named_in_the_note(monkeypatch: pytest.MonkeyPatch) -> None:
    """A parse that raised leaves the file out of `parsed`, as one past its limits does,
    and the note says so: the answer names the file it did not parse, and the note is
    one a later read does not change."""
    from server.code.app.index import ingest_parse
    from server.code.app.index.ingest_stats import error_text

    sources = {PATH: POST.encode(), "src/bad.sh": b"echo 1\n"}
    real = ingest_parse.parse_with_outcome

    def parse(path: str, src: bytes) -> Any:
        if path == "src/bad.sh":
            return None, error_text("parse", ValueError("grammar error")), True
        return real(path, src)

    monkeypatch.setattr(ingest_parse, "parse_with_outcome", parse)
    ov = po.PrOverlay(
        pr_number=7, changed_paths=list(sources), hunks={p: [(1, 1)] for p in sources}
    )

    async def read(path: str) -> bytes:
        return sources[path]

    asyncio.run(
        po._parse_post_image(
            _Repo(), "acme", "code-ch", ov, read=read, path_prefixes=(), table_at=None
        )
    )
    assert ov.parsed == [PATH] and ov.unreached == 0
    assert ov.note == "1 changed file(s) whose parse failed"
    assert not po.note_may_change(ov.note)


def test_an_open_brief_is_unstored_only_while_its_overlay_may_read_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file the parse window did not reach is read by a later request, so that brief is
    not stored; a file whose parse ran past its limits parses the same way again, so that
    brief is stored as it is, with the note that says so."""
    from server.code.app.index import review_brief_build as rbb

    note = (
        f"1 changed file(s) {po.NOT_REACHED}: the request's parse time was spent"
        " or a parse could not run"
    )

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        return {"pr_number": inp.pr_number, "overlay_note": note}

    class Repo:
        def __init__(self) -> None:
            self.inserted: list[Any] = []

        async def get_state(self, *a: Any) -> str:
            return ""

        async def insert_rows(self, table: str, rows: list[Any]) -> None:
            self.inserted.append(table)

    monkeypatch.setattr(rbb, "build_brief", build_brief)
    repo = Repo()
    payload = asyncio.run(
        rbb.build_for_open(
            repo,
            "acme",
            "code-ch",
            git_dir="",
            pr_number=7,
            title="",
            head_sha="cd" * 20,
            base_sha="ef" * 20,
            call=None,
            diff=DIFF,  # type: ignore[arg-type]
        )
    )
    assert repo.inserted == [] and payload["overlay_note"] == note and payload["stored"] is False

    def again() -> dict[str, Any]:
        return asyncio.run(
            rbb.build_for_open(
                repo,
                "acme",
                "code-ch",
                git_dir="",
                pr_number=7,
                title="",
                head_sha="cd" * 20,
                base_sha="ef" * 20,
                call=None,
                diff=DIFF,  # type: ignore[arg-type]
            )
        )

    note = "1 changed file(s) whose parse ran past its limits"
    payload = again()
    assert repo.inserted == ["code_review_briefs"] and "stored" not in payload
    assert payload["overlay_note"] == note


def test_the_event_loop_runs_while_an_overlay_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_parse_timeout_s", 0.5)
    slow = "a=(" * 30_000  # the Bash grammar parses it in tens of seconds
    img = po.PostImage(pr_number=7, files={"src/slow.sh": slow}, diff="")
    ticks = 0

    async def run() -> None:
        nonlocal ticks
        parse = asyncio.ensure_future(po.load_posted_overlay(_Repo(), "acme", "code-ch", img))
        while not parse.done():
            await asyncio.sleep(0.01)
            ticks += 1
        await parse

    asyncio.run(run())
    assert ticks >= 3  # a parse on the event loop would let it tick once


def test_one_overlay_parse_runs_at_a_time_in_a_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    active, most = 0, 0
    lock = threading.Lock()

    def parse(path: str, source: bytes) -> Any:
        nonlocal active, most
        with lock:
            active += 1
            most = max(most, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return None, po._Facts((), frozenset(), False)

    monkeypatch.setattr(po, "_parsed_facts", parse)

    async def many() -> None:
        deadline = time.monotonic() + 60
        scope = ("acme", "code-ch")
        await asyncio.gather(
            *(po._file_facts(scope, f"f{i}.go", b"", f"d{i}", deadline) for i in range(5))
        )

    asyncio.run(many())
    assert most == 1


async def _settled() -> None:
    """Until the overlay parses in progress end (at most 10 s)."""
    running = {task for _key, task in po._RUNNING.values()}
    if running:
        await asyncio.wait(running, timeout=10)


def _slow_facts(seconds: float) -> Any:
    def parse(path: str, source: bytes) -> Any:
        time.sleep(seconds)
        return None, po._Facts((path,), frozenset(), False)

    return parse


def test_a_request_waiting_past_its_window_leaves_the_file_unreached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(po, "_parsed_facts", _slow_facts(1.0))

    async def two() -> list[Any]:
        scope = ("acme", "code-ch")
        first = asyncio.ensure_future(
            po._file_facts(scope, "a.go", b"", "a", time.monotonic() + 60)
        )
        await asyncio.sleep(0.05)
        second = await po._file_facts(scope, "b.go", b"", "b", time.monotonic() + 0.05)
        return [await first, second]

    first, second = asyncio.run(two())
    assert first is not None and second is None


def test_a_parse_is_kept_when_its_request_went_away(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(po, "_parsed_facts", _slow_facts(0.1))

    async def cancelled() -> None:
        task = asyncio.ensure_future(
            po._file_facts(("acme", "code-ch"), "a.go", b"", "a", time.monotonic() + 60)
        )
        await asyncio.sleep(0.02)
        task.cancel()
        await _settled()

    asyncio.run(cancelled())
    assert po._FILE_FACTS.get(("a.go", "a")) == po._Facts(("a.go",), frozenset(), False)


def test_another_namespace_is_not_held_to_the_first_ones_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the turn is per namespace; the pool's one thread still runs jobs in order
    monkeypatch.setattr(po, "_parsed_facts", _slow_facts(0.3))

    async def two() -> list[Any]:
        first = asyncio.ensure_future(
            po._file_facts(("acme", "one"), "a.go", b"", "a", time.monotonic() + 60)
        )
        await asyncio.sleep(0.05)
        second = await po._file_facts(("acme", "two"), "b.go", b"", "b", time.monotonic() + 0.05)
        return [await first, second]

    first, second = asyncio.run(two())
    assert first is not None and second is not None


def test_a_started_parse_is_not_waited_for_past_one_deadline_after_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_parse_timeout_s", 0.1)
    monkeypatch.setattr(po, "_parsed_facts", _slow_facts(0.5))

    async def late() -> tuple[Any, float]:
        scope = ("acme", "code-ch")
        asyncio.ensure_future(po._file_facts(scope, "a.go", b"", "a", time.monotonic() + 60))
        await asyncio.sleep(0.02)
        start = time.monotonic()
        # the window and one deadline after it have passed: no wait
        got = await po._file_facts(scope, "a.go", b"", "a", time.monotonic() - 1)
        waited = time.monotonic() - start
        await _settled()
        return got, waited

    got, waited = asyncio.run(late())
    assert got is None and waited < 0.3
    assert po._FILE_FACTS.get(("a.go", "a")) is not None


def test_edges_not_reached_past_the_window_are_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    source = POST.encode()
    ov = po.PrOverlay(pr_number=7, changed_paths=[PATH], hunks={PATH: [(1, 1)]})

    async def read(path: str) -> bytes:
        return source

    asyncio.run(
        po._parse_post_image(
            _Repo(), "acme", "code-ch", ov, read=read, path_prefixes=(), table_at=None
        )
    )
    po._FILE_EDGES.clear()  # the facts stay cached: the edges need a parse again
    monkeypatch.setattr(settings, "code_pr_overlay_parse_window_s", 1e-9)
    monkeypatch.setattr(settings, "code_parse_timeout_s", 1e-9)
    again = po.PrOverlay(pr_number=7, changed_paths=[PATH], hunks={PATH: [(1, 1)]})
    asyncio.run(
        po._parse_post_image(
            _Repo(), "acme", "code-ch", again, read=read, path_prefixes=(), table_at=None
        )
    )
    assert again.symbols and again.edges == [] and again.unreached == 1


@pytest.mark.parametrize(
    ("err", "ran"),
    [("parse: ParseTimeout", True), ("parse: ValueError", True), ("parse: OSError", False)],
)
def test_an_edge_parse_that_fails_is_not_reached_and_not_kept(
    monkeypatch: pytest.MonkeyPatch, err: str, ran: bool
) -> None:
    """A file whose facts are cached needs its parse again for its edges. The same content
    parsed within its limits, so a parse that fails now, past its limits, raised or could
    not run, is the machine's: the file is not reached, no edges are kept, and a later
    read parses it."""
    from server.code.app.index import ingest_parse

    source = POST.encode()

    async def read(path: str) -> bytes:
        return source

    def overlay() -> po.PrOverlay:
        out = po.PrOverlay(pr_number=7, changed_paths=[PATH], hunks={PATH: [(1, 1)]})
        asyncio.run(
            po._parse_post_image(
                _Repo(), "acme", "code-ch", out, read=read, path_prefixes=(), table_at=None
            )
        )
        return out

    ov = overlay()
    assert ov.edges and ov.note == ""
    po._FILE_EDGES.clear()  # the facts stay cached: the edges need a parse again
    with monkeypatch.context() as m:
        m.setattr(ingest_parse, "parse_with_outcome", lambda path, src: (None, err, ran))
        again = overlay()
    assert again.symbols and again.edges == [] and again.unreached == 1
    assert po.NOT_REACHED in again.note and po.note_may_change(again.note)
    assert len(po._FILE_EDGES) == 0
    assert overlay().edges == ov.edges


def test_a_started_parse_that_ends_within_one_deadline_is_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_parse_timeout_s", 2.0)
    monkeypatch.setattr(po, "_parsed_facts", _slow_facts(0.2))

    async def late() -> Any:
        scope = ("acme", "code-ch")
        asyncio.ensure_future(po._file_facts(scope, "a.go", b"", "a", time.monotonic() + 60))
        await asyncio.sleep(0.02)
        # the window has just passed: the running parse ends within one deadline
        return await po._file_facts(scope, "a.go", b"", "a", time.monotonic() - 0.01)

    assert asyncio.run(late()) is not None


def test_a_mirrored_overlay_with_unreached_files_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def head(git_dir: str, *refs: str) -> dict[str, str]:
        return {refs[0]: "cd" * 20, refs[-1]: "ab" * 20}  # the pull head, the branch tip

    async def base(git_dir: str, head: str, ref: str) -> str:
        return "ef" * 20

    async def run(git_dir: str, *args: str) -> str:
        return DIFF

    async def names(git_dir: str, base: str, head: str) -> list[str]:
        return [PATH]

    async def show(git_dir: str, head: str, path: str, **kw: Any) -> bytes:
        return POST.encode()

    for name, fake in (
        ("ref_tips", head),
        ("merge_base", base),
        ("run", run),
        ("diff_name_only", names),
        ("show_file", show),
    ):
        monkeypatch.setattr(gitrepo, name, fake)

    def load() -> po.PrOverlay:
        return asyncio.run(
            po.load_pr_overlay(
                _Repo(), "acme", "code-ch", git_dir="/m", pr_number=7, branch="master"
            )
        )

    monkeypatch.setattr(settings, "code_pr_overlay_parse_window_s", 1e-9)
    partial = load()
    assert partial.unreached == 1
    monkeypatch.setattr(settings, "code_pr_overlay_parse_window_s", 60.0)
    later = load()
    assert later is not partial and later.symbols and later.unreached == 0
    assert load() is later  # a complete overlay is cached


def test_a_mirrored_overlay_is_cached_for_the_namespace_it_classified_against(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The branches of one repository share the mirror, and an overlay says `added` of a
    function the asking namespace's index lacks. One built for a namespace that lacks
    `loadDataParts` is not the answer for a namespace that holds it."""

    class _OlderIndex(_Repo):
        async def name_candidates(
            self, org: str, ns: str, names: list[str]
        ) -> dict[str, list[tuple[str, str, str]]]:
            return {}

    async def head(git_dir: str, *refs: str) -> dict[str, str]:
        return {refs[0]: "cd" * 20, refs[-1]: "ab" * 20}  # the pull head, the branch tip

    async def base(git_dir: str, head: str, ref: str) -> str:
        return "ef" * 20

    async def run(git_dir: str, *args: str) -> str:
        return DIFF

    async def names(git_dir: str, base: str, head: str) -> list[str]:
        return [PATH]

    async def show(git_dir: str, head: str, path: str, **kw: Any) -> bytes:
        return POST.encode()

    for name, fake in (
        ("ref_tips", head),
        ("merge_base", base),
        ("run", run),
        ("diff_name_only", names),
        ("show_file", show),
    ):
        monkeypatch.setattr(gitrepo, name, fake)

    def added(repo: Any, ns: str) -> list[str]:
        ov = asyncio.run(
            po.load_pr_overlay(repo, "acme", ns, git_dir="/m", pr_number=7, branch="master")
        )
        return sorted(s.name for s in ov.added)

    assert added(_OlderIndex(), "code-ch-old") == ["checkPartsLimit", "loadDataParts"]
    assert added(_Repo(), "code-ch") == ["checkPartsLimit"]


def test_a_queued_parse_started_too_late_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_parse_timeout_s", 0.05)
    calls: list[str] = []

    def parse(path: str, source: bytes) -> Any:
        calls.append(path)
        time.sleep(0.4)
        return None, po._Facts((path,), frozenset(), False)

    monkeypatch.setattr(po, "_parsed_facts", parse)

    async def queued() -> Any:
        # one namespace's job runs on the pool's thread and another's is queued ahead
        for ns in ("one", "two"):
            asyncio.ensure_future(
                po._file_facts(("acme", ns), f"{ns}.go", b"", ns, time.monotonic() + 60)
            )
        await asyncio.sleep(0.02)
        got = await po._file_facts(("acme", "three"), "c.go", b"", "c", time.monotonic() + 0.05)
        await _settled()
        return got

    assert asyncio.run(queued()) is None
    assert sorted(calls) == ["one.go", "two.go"]  # the late job never ran
    assert po._FILE_FACTS.get(("c.go", "c")) is None


# ---- what a cached overlay depends on ---------------------------------------------------

FIRST_HUNK_ONLY = f"""\
diff --git a/{PATH} b/{PATH}
--- a/{PATH}
+++ b/{PATH}
@@ -2,0 +3,6 @@
+void MergeTreeData::checkPartsLimit(size_t n)
"""
PULL_REF = "refs/pull/7/head"


class _Mirror:
    """The bare mirror the branches of one repository share: the PR's head, each
    branch's tip, and what git answers for a tip's merge-base with the head and for
    the range from that base to the head."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.head = "cd" * 20
        self.tips = {"master": "a1" * 20, "release": "b2" * 20}
        self.bases = {"a1" * 20: "c3" * 20, "b2" * 20: "d4" * 20}
        self.diffs = {"c3" * 20: DIFF, "d4" * 20: FIRST_HUNK_ONLY}
        for name, fake in (
            ("ref_tips", self.ref_tips),
            ("merge_base", self.merge_base),
            ("run", self.run),
            ("diff_name_only", self.names),
            ("show_file", self.show),
        ):
            monkeypatch.setattr(gitrepo, name, fake)

        async def covered(*a: Any, **kw: Any) -> bool:
            return True  # the indexed head contains the pull head

        monkeypatch.setattr(commit_coverage, "covered", covered)

    def move(self, branch: str, tip: str, base: str, diff: str) -> None:
        self.tips[branch] = tip
        self.bases[tip] = base
        self.diffs[base] = diff

    async def ref_tips(self, git_dir: str, *refs: str) -> dict[str, str]:
        out = {PULL_REF: self.head}
        out.update({f"refs/heads/{b}": t for b, t in self.tips.items()})
        return {r: out[r] for r in refs if r in out}

    async def merge_base(self, git_dir: str, head: str, ref: str) -> str:
        return self.bases[self.tips.get(ref.removeprefix("refs/heads/"), ref)]

    async def run(self, git_dir: str, *args: str) -> str:
        return self.diffs[args[-2]]

    async def names(self, git_dir: str, base: str, head: str) -> list[str]:
        return [PATH]

    async def show(self, git_dir: str, head: str, path: str, **kw: Any) -> bytes:
        return POST.encode()


def _shape(ov: po.PrOverlay) -> tuple[str, dict[str, str]]:
    return ov.base_sha, {s.name: s.status for s in ov.symbols}


def _load(repo: Any, branch: str = "master", **kw: Any) -> po.PrOverlay:
    return asyncio.run(
        po.load_pr_overlay(repo, "acme", "code-ch", git_dir="/m", pr_number=7, branch=branch, **kw)
    )


ON_MASTER = ("c3" * 20, {"checkPartsLimit": "added", "loadDataParts": "modified"})
ON_RELEASE = ("d4" * 20, {"checkPartsLimit": "added", "loadDataParts": "unchanged"})


@pytest.mark.parametrize("order", [("master", "release"), ("release", "master")])
def test_a_pr_read_against_two_branches_of_one_mirror_gets_each_its_own_overlay(
    monkeypatch: pytest.MonkeyPatch, order: tuple[str, str]
) -> None:
    """The overlay is the PR's head against its merge-base with the branch, so the
    branch decides the diff and what the hunks classify as `modified`."""
    _Mirror(monkeypatch)
    repo = _Repo()
    want = {"master": ON_MASTER, "release": ON_RELEASE}
    first = _load(repo, order[0])
    second = _load(repo, order[1])
    assert _shape(first) == want[order[0]]
    assert _shape(second) == want[order[1]]
    assert _load(repo, order[0]) is first  # each is still cached
    assert _load(repo, order[1]) is second


def test_a_branch_that_moved_is_not_served_the_overlay_of_its_old_tip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mirror = _Mirror(monkeypatch)
    repo = _Repo()
    before = _load(repo)
    assert _shape(before) == ON_MASTER
    assert _load(repo) is before  # the same tip is a hit
    mirror.move("master", "e5" * 20, "f6" * 20, FIRST_HUNK_ONLY)
    after = _load(repo)
    assert _shape(after) == ("f6" * 20, ON_RELEASE[1])
    assert after.diff == FIRST_HUNK_ONLY


def test_unrelated_histories_are_no_merge_base_and_no_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """git's quiet exit 1 is an answer: the overlay is off with `no_merge_base`, and
    nothing is noted."""
    _Mirror(monkeypatch)

    async def unrelated(git_dir: str, head: str, ref: str) -> str:
        return ""

    monkeypatch.setattr(gitrepo, "merge_base", unrelated)
    with degradations.unit():
        ov = _load(_Repo())
        assert degradations.current() == []
    assert (ov.ok, ov.disclosure()["overlay_note"]) == (False, po.NO_MERGE_BASE)


def test_an_overlay_whose_diff_git_could_not_read_is_off_and_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `git diff` that failed is no PR without changes: the overlay is off with
    `error`, which a later read may change, and it is not cached, so the next read reads
    the diff."""
    mirror = _Mirror(monkeypatch)

    async def fail(git_dir: str, *args: str) -> str:
        raise gitrepo.GitError("fatal: bad object")

    monkeypatch.setattr(gitrepo, "run", fail)
    repo = _Repo()
    failed = _load(repo)
    note = failed.disclosure()["overlay_note"]
    assert (failed.ok, note, failed.symbols) == (False, po.LOAD_FAILED, [])
    assert po.note_may_change(note)
    monkeypatch.setattr(gitrepo, "run", mirror.run)
    read = _load(repo)
    assert read is not failed and read.ok and _shape(read) == ON_MASTER


def test_a_changed_file_git_could_not_read_turns_the_overlay_off_and_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-image read git died on raises out of the load, so nothing is cached; the op
    reading the overlay answers `error` and names it, and the next load reads again."""
    from server.code.app.symbol import edges

    mirror = _Mirror(monkeypatch)

    async def dead(git_dir: str, head: str, path: str, **kw: Any) -> bytes:
        raise gitrepo.GitError(f"git cat-file {path}: no reply")

    monkeypatch.setattr(gitrepo, "show_file", dead)
    repo = _Repo()
    with pytest.raises(gitrepo.GitError):
        _load(repo)

    async def overlay(*a: Any, **kw: Any) -> po.PrOverlay:
        return await po.load_pr_overlay(
            repo, "acme", "code-ch", git_dir="/m", pr_number=7, branch="master"
        )

    monkeypatch.setattr(po, "overlay_for_namespace", overlay)

    async def read() -> tuple[po.PrOverlay, list[str]]:
        with degradations.unit():
            ov = await edges._pr_overlay(repo, "acme", "code-ch", 7)
            return ov, degradations.current()

    off, notes = asyncio.run(read())
    assert off.disclosure()["overlay_note"] == po.LOAD_FAILED
    assert notes == ["code_index: pr_overlay_unread (GitError)"]
    monkeypatch.setattr(gitrepo, "show_file", mirror.show)
    assert _shape(_load(repo)) == ON_MASTER


class _MovingIndex(_Repo):
    """An index whose name table moves: from the second indexed commit on, or after a
    pass that rewrote it at the same commit (its state generation moved), it defines
    `loadDataParts`."""

    def __init__(self) -> None:
        self.head = "idx1"
        self.generation = 1
        self.defines = False

    async def name_candidates(
        self, org: str, ns: str, names: list[str]
    ) -> dict[str, list[tuple[str, str, str]]]:
        return await super().name_candidates(org, ns, names) if self.defines else {}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.head

    async def state_generation(self, org: str, ns: str) -> int:
        return self.generation


def test_an_index_that_moved_is_not_served_what_the_old_one_classified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Mirror(monkeypatch)
    repo = _MovingIndex()
    old = _load(repo)
    assert sorted(s.name for s in old.added) == ["checkPartsLimit", "loadDataParts"]
    assert _load(repo) is old  # the same index head is a hit
    repo.head, repo.defines = "idx2", True
    new = _load(repo)
    assert _shape(new) == ON_MASTER


def test_a_name_table_rewritten_at_the_same_indexed_commit_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reconcile or a compiler-tier apply adds a definition while the indexed commit
    stays, then records its state. The overlay and the name answers it read are both
    kept under the state generation, so the next read classifies against the new table."""
    _Mirror(monkeypatch)
    repo = _MovingIndex()
    old = _load(repo)
    assert sorted(s.name for s in old.added) == ["checkPartsLimit", "loadDataParts"]
    assert _load(repo) is old
    repo.generation, repo.defines = 2, True  # the head stays idx1
    assert _shape(_load(repo)) == ON_MASTER


def test_a_mirrored_overlay_hit_reads_the_indexed_commit_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Mirror(monkeypatch)

    class Counting(_MovingIndex):
        reads = 0
        generations = 0

        async def get_state(self, org: str, ns: str, key: str) -> str:
            self.reads += 1
            return await super().get_state(org, ns, key)

        async def state_generation(self, org: str, ns: str) -> int:
            self.generations += 1
            return await super().state_generation(org, ns)

    repo = Counting()
    first = _load(repo)
    assert (repo.reads, repo.generations) == (1, 1)  # placing and keying share the read
    assert _load(repo) is first
    assert (repo.reads, repo.generations) == (2, 2)  # a hit costs those two point reads


def test_a_pr_read_under_another_path_scope_is_not_served_the_first_scope_overlay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Mirror(monkeypatch)
    repo = _Repo()
    scoped = _load(repo, path_prefixes=("src/",))
    assert [s.name for s in scoped.added] == ["checkPartsLimit"]
    elsewhere = _load(repo, path_prefixes=("lib/",))
    assert elsewhere.symbols == []
    assert _load(repo, path_prefixes=("src/",)) is scoped


def test_a_posted_overlay_is_not_served_across_an_index_move() -> None:
    repo = _MovingIndex()
    img = _img()
    old = asyncio.run(po.load_posted_overlay(repo, "acme", "code-ch", img))
    assert sorted(s.name for s in old.added) == ["checkPartsLimit", "loadDataParts"]
    repo.head, repo.defines = "idx2", True
    new = asyncio.run(po.load_posted_overlay(repo, "acme", "code-ch", img))
    assert [s.name for s in new.added] == ["checkPartsLimit"]
    assert asyncio.run(po.load_posted_overlay(repo, "acme", "code-ch", img)) is new


def test_a_posted_overlay_is_not_served_across_a_name_table_rewrite_at_the_same_commit() -> None:
    repo = _MovingIndex()
    img = _img()
    old = asyncio.run(po.load_posted_overlay(repo, "acme", "code-ch", img))
    assert sorted(s.name for s in old.added) == ["checkPartsLimit", "loadDataParts"]
    repo.generation, repo.defines = 2, True  # the head stays idx1
    new = asyncio.run(po.load_posted_overlay(repo, "acme", "code-ch", img))
    assert [s.name for s in new.added] == ["checkPartsLimit"]


def test_a_posted_overlay_of_the_same_files_labels_the_head_it_was_sent_with() -> None:
    first = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", _img(head_sha="aa")))
    second = asyncio.run(po.load_posted_overlay(_Repo(), "acme", "code-ch", _img(head_sha="bb")))
    assert (first.head_sha, second.head_sha) == ("aa", "bb")
