"""Multi-repo configuration contract (code/domain/index/repos.py).

GATE: an invalid LOOM_CODE_REPOS_JSON must degrade loudly to the scalar
single-repo config — a typo in one env var must never silently stop all
indexing — and per-entry fields fall back to the scalars so repo #2 only
declares what differs.
"""

from __future__ import annotations

import pytest

from server.code.domain.index.repos import configured_repos, repo_for_namespace
from server.core.diagnostics import public_log
from server.settings import settings
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines


@pytest.fixture(autouse=True)
def _scalars(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "code_org", "clickhouse")
    monkeypatch.setattr(settings, "code_namespace", "code-clickhouse")
    monkeypatch.setattr(settings, "code_repo", "ClickHouse/ClickHouse")
    monkeypatch.setattr(settings, "code_git_dir", "var/code_repos/clickhouse.git")
    monkeypatch.setattr(settings, "code_path_prefixes", "src/,base/")
    monkeypatch.setattr(settings, "code_github_token", "tok-scalar")
    monkeypatch.setattr(settings, "code_repos_json", "")


def test_empty_json_yields_scalar_repo() -> None:
    repos = configured_repos()
    assert len(repos) == 1
    assert repos[0].namespace == "code-clickhouse"
    assert repos[0].path_prefixes == ("src/", "base/")


def test_entries_fall_back_to_scalars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse"},'
        ' {"namespace": "code-loom", "repo": "ClickHouse/loom",'
        '  "git_dir": "var/code_repos/loom.git", "path_prefixes": "server/,sdk/"}]',
    )
    repos = configured_repos()
    assert [r.namespace for r in repos] == ["code-clickhouse", "code-loom"]
    # entry 1 inherits every scalar — except the prefixes: an
    # entry that names none indexes its whole tree, the scalar default being
    # ClickHouse-shaped
    assert repos[0].repo == "ClickHouse/ClickHouse"
    assert repos[0].github_token == "tok-scalar"
    assert repos[0].path_prefixes == ("",)
    assert "src/Foo.cpp".startswith(repos[0].path_prefixes) and "docs/a.md".startswith(
        repos[0].path_prefixes
    )
    # entry 2 overrides what it declares, inherits the rest
    assert repos[1].repo == "ClickHouse/loom"
    assert repos[1].path_prefixes == ("server/", "sdk/")
    assert repos[1].github_token == "tok-scalar"
    assert repos[1].git_branch == repos[0].git_branch


def test_an_entry_takes_its_prefixes_as_a_json_list_or_a_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-a", "git_dir": "var/code_repos/a.git",'
        '  "path_prefixes": ["server/", "sdk/"]},'
        ' {"namespace": "code-b", "git_dir": "var/code_repos/b.git", "path_prefixes": "server/"}]',
    )
    assert [r.path_prefixes for r in configured_repos()] == [("server/", "sdk/"), ("server/",)]


def test_an_entry_names_its_producer_or_leaves_it_to_the_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-a"}, {"namespace": "code-b", "scip_producer": "clang"}]',
    )
    assert [r.scip_producer for r in configured_repos()] == ["", "clang"]


def test_an_entry_names_its_git_proxy_identity_and_a_malformed_one_skips_the_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry without one takes the deployment's default at fetch time; one that
    names something else is not fetched under a guess."""
    from server.code.domain.index import repos

    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-a", "git_proxy_identity": "acme.widgets-indexer"},'
        ' {"namespace": "code-b"},'
        ' {"namespace": "code-c", "git_proxy_identity": "acme:widgets"},'
        ' {"namespace": "code-d", "git_proxy_identity": 7}]',
    )
    listed = {r.namespace: r.git_proxy_identity for r in configured_repos()}
    assert listed == {"code-a": "acme.widgets-indexer", "code-b": ""}
    for skipped in ("code-c", "code-d"):
        (reason,) = repos.config_errors_for(skipped)
        assert "git_proxy_identity" in reason and "skipped" in reason


def test_an_entry_names_its_indexer(monkeypatch: pytest.MonkeyPatch) -> None:
    """`indexer` says who builds the entry's index. The scalar entry and an entry that
    names none are this deployment's own. A value that is neither skips the entry:
    indexing it here would clone a repository the operator meant another instance to
    index."""
    from server.code.domain.index import repos

    assert [(r.namespace, r.indexer) for r in configured_repos()] == [("code-clickhouse", "local")]
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-a", "indexer": "external"},'
        ' {"namespace": "code-b"},'
        ' {"namespace": "code-c", "indexer": " Local "},'
        ' {"namespace": "code-d", "indexer": "elsewhere"}]',
    )
    listed = configured_repos()
    assert [(r.namespace, r.indexer) for r in listed] == [
        ("code-a", "external"),
        ("code-b", "local"),
        ("code-c", "local"),
    ]
    assert [repos.externally_indexed(r) for r in listed] == [True, False, False]
    assert not repos.externally_indexed(None)
    assert [r.namespace for r in repos.local_repos()] == ["code-b", "code-c"]
    (reason,) = repos.config_errors_for("code-d")
    assert reason == "code repo code-d skipped: indexer 'elsewhere' is not local|external"
    assert repos.config_error_count() == 1


def test_an_externally_indexed_entry_shares_a_directory_only_with_its_own_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork and its upstream derive one clone directory, and the second of the two
    entries is skipped for it, whichever of them another instance indexes: entries on one
    `git_dir` are read as branches of one repository (`trunk_entry`), though an
    externally indexed one holds no clone. A release branch of the same repository
    shares the directory, whoever indexes it."""
    from server.code.domain.index import repos

    upstream = '{"namespace": "code-up", "repo": "acme/widgets"%s}'
    fork = '{"namespace": "code-fork", "repo": "other/widgets"%s}'
    release = '{"namespace": "code-rel", "repo": "acme/widgets", "git_branch": "release/1"%s}'
    external = ', "indexer": "external"'
    for first, second in (
        (upstream % "", fork % ""),
        (upstream % "", fork % external),
        (upstream % external, fork % ""),
        (upstream % external, fork % external),
    ):
        monkeypatch.setattr(settings, "code_repos_json", f"[{first}, {second}]")
        assert [r.namespace for r in configured_repos()] == ["code-up"]
        (reason,) = repos.config_errors_for("code-fork")
        assert "is held by code-up with another git_remote" in reason
    for first, second in (
        (upstream % "", release % external),
        (upstream % external, release % ""),
    ):
        monkeypatch.setattr(settings, "code_repos_json", f"[{first}, {second}]")
        up, rel = configured_repos()
        assert (up.namespace, rel.namespace) == ("code-up", "code-rel")
        assert up.git_dir == rel.git_dir and up.git_remote == rel.git_remote
        assert repos.trunk_entry(rel, [up, rel]) is up
        assert repos.config_error_count() == 0


def test_an_entry_whose_namespace_could_name_a_tier_tree_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tier's working tree is `<checkout>.<producer>`; a dot in a namespace could make
    it another entry's checkout. Other names are kept as they are."""
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-a"}, {"namespace": "code-a.python"}, {"namespace": "code_b"}]',
    )
    assert [r.namespace for r in configured_repos()] == ["code-a", "code_b"]


def test_invalid_json_degrades_to_scalar(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_repos_json", "{not json")
    repos = configured_repos()
    assert len(repos) == 1 and repos[0].namespace == "code-clickhouse"


@pytest.mark.parametrize("raw", ['{"namespace": "code-loom"}', '"code-loom"'])
def test_json_that_is_not_an_array_degrades_to_scalar(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setattr(settings, "code_repos_json", raw)
    repos = configured_repos()
    assert len(repos) == 1 and repos[0].namespace == "code-clickhouse"


@pytest.mark.parametrize("raw", ["[]", " [ ] "])
def test_an_empty_array_configures_no_entries_and_is_no_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str
) -> None:
    """`LOOM_CODE_REPOS_JSON=[]` names no operator entry (the repositories all come
    from the registry), so nothing is configured and nothing is wrong: no scalar entry,
    no ERROR line and no count on the config-error gauge."""
    import logging

    from server.code.domain.index import repos

    monkeypatch.setattr(repos, "_config_errors", {})
    monkeypatch.setattr(repos, "_config_errors_logged", set())
    monkeypatch.setattr(repos, "_config_evaluated", False)
    monkeypatch.setattr(settings, "code_repos_json", raw)
    with caplog.at_level(logging.ERROR, logger="loom.code_index.repos"):
        assert configured_repos() == []
    assert repos.config_error_count() == 0
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


def test_malformed_json_and_a_non_array_keep_their_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The other side: unparseable JSON and a value that is not an array stay an
    ERROR with the scalar fallback, so a typo still degrades loudly."""
    import logging

    from server.code.domain.index import repos

    for raw in ("{not json", '{"namespace": "code-loom"}', "null"):
        monkeypatch.setattr(repos, "_config_errors", {})
        monkeypatch.setattr(repos, "_config_errors_logged", set())
        monkeypatch.setattr(repos, "_config_evaluated", False)
        monkeypatch.setattr(settings, "code_repos_json", raw)
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="loom.code_index.repos"):
            assert [r.namespace for r in configured_repos()] == ["code-clickhouse"]
        assert repos.config_error_count() == 1, raw
        assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1, raw


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_a_config_error_met_where_diagnostics_are_not_public_is_logged_later(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: NotPublic
) -> None:
    """A code search under private work, or later in a marked request, that first reads a
    malformed configuration writes no line and keeps no key, while the gauge counts the
    error: the next ordinary read logs it, once."""
    import logging

    from server.code.domain.index import repos

    monkeypatch.setattr(repos, "_config_errors", {})
    monkeypatch.setattr(repos, "_config_errors_logged", set())
    monkeypatch.setattr(repos, "_config_evaluated", False)
    monkeypatch.setattr(settings, "code_repos_json", "{not json")
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    lines = unfiltered_lines(monkeypatch, repos.logger)  # what caplog's filter would hide
    with caplog.at_level(logging.ERROR, logger=repos.logger.name):
        with not_public(kind):
            configured_repos()
        assert lines == []
        assert repos.config_error_count() == 1
        configured_repos()
        configured_repos()
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


def test_duplicate_and_nameless_entries_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "a"}, {"namespace": "a"}, {"repo": "x/y"}]',
    )
    repos = configured_repos()
    assert [r.namespace for r in repos] == ["a"]


def test_repo_for_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "a"}, {"namespace": "b", "org": "other"}]',
    )
    assert repo_for_namespace("clickhouse", "a") is not None
    assert repo_for_namespace("other", "b") is not None
    assert repo_for_namespace("clickhouse", "b") is None
    assert repo_for_namespace("clickhouse", "zzz") is None


def test_backfill_index_exit_code_tolerates_rate_not_perfection() -> None:
    from server.cli.code_backfill import backfill_index_exit_code

    # one pathological generated file in 10K must not exit 1 and abort a
    # `set -e` deploy before embeddings
    assert backfill_index_exit_code(10234, 1) == 0
    assert backfill_index_exit_code(10234, 102) == 0  # exactly 1%
    assert backfill_index_exit_code(10234, 103) == 1  # above the rate
    # small delta passes stay strict: one error IS the signal
    assert backfill_index_exit_code(3, 1) == 1
    assert backfill_index_exit_code(99, 1) == 1
    assert backfill_index_exit_code(100, 1) == 0
    assert backfill_index_exit_code(0, 0) == 0


def test_config_error_is_logged_once_then_read_as_a_gauge(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A config error would otherwise be logged once per worker pass and per
    metrics export. A condition is logged once per process; `config_error_count()` carries
    whether it still holds, for the `loom.code.repos_config_errors` gauge."""
    import logging

    from server.code.domain.index import repos

    monkeypatch.setattr(repos, "_config_errors", {})
    monkeypatch.setattr(repos, "_config_errors_logged", set())
    monkeypatch.setattr(repos, "_config_evaluated", False)
    assert repos.config_error_count() is None, "no observation before the first call"

    monkeypatch.setattr(settings, "code_repos_json", "{not json")
    with caplog.at_level(logging.ERROR, logger="loom.code_index.repos"):
        for _ in range(5):
            assert [r.namespace for r in configured_repos()] == ["code-clickhouse"]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]
    assert "logged once per process" in errors[0].getMessage()
    assert repos.config_error_count() == 1

    # Per-entry conditions are states too, keyed so each logs once.
    caplog.clear()
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse"}, {"repo": "x/y"}, {"namespace": "code-clickhouse"}]',
    )
    with caplog.at_level(logging.ERROR, logger="loom.code_index.repos"):
        configured_repos()
        configured_repos()
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 2
    assert repos.config_error_count() == 2

    # The condition clears: the gauge reads 0 and nothing more is logged.
    caplog.clear()
    monkeypatch.setattr(settings, "code_repos_json", '[{"namespace": "code-clickhouse"}]')
    with caplog.at_level(logging.ERROR, logger="loom.code_index.repos"):
        configured_repos()
    assert repos.config_error_count() == 0
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]
