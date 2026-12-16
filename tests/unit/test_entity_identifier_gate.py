"""Identifiers merge only with another spelling of themselves.

String similarity scores `paymentserror`/`paymenterror` and `decisions.py`/`decision.py`
above the fuzzy gate, so without this gate one entity node held both and every edge of
the second landed on the first.
"""

from __future__ import annotations

import pytest

from server.memory.app.entity_resolution import (
    EntityResolutionDecision,
    choose_canonical_candidate,
)
from server.memory.domain.graph_quality import (
    canonical_entity_text,
    identifier_key,
    identifier_kind,
    identifier_mismatch,
)

SHA = "3f2a9c1d4e5b6a7980c1d2e3f4a5b6c7d8e9f012"


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("paymentserror", "error"),
        ("error:paymentserror", "error"),
        ("https://x.com/p q 1 f", "url"),
        ("a/server/x.py", "file"),
        ("/server/x.py", "file"),
        ("src/x.js", "file"),
        ("server/x.py:469", "file"),
        ("x.py:12:3", "file"),
        ("ghcr.io/acme/api:16", "file"),
        ("v1.2.3", "version"),
        ("1.2.3", ""),
        ("2024/01/05", ""),
        ("2024.01.05", ""),
        ("commit:abc123", "commit"),
        (SHA, "commit"),
        ("commit: see the log", ""),
        ("error: the build failed", ""),
        ("ci/cd", ""),
        ("tcp/ip", ""),
        ("r/datascience", ""),
        ("node.js", ""),
        ("d3.js", ""),
        ("socket.io", ""),
        ("example.com", ""),
        ("u.s", ""),
        ("billing service", ""),
    ],
)
def test_identifier_kind(text: str, kind: str) -> None:
    assert identifier_kind(text) == kind


def test_identifier_key_drops_only_spelling_differences() -> None:
    assert identifier_key("a/server/x.py") == identifier_key("b/server/x.py") == "server/x.py"
    assert identifier_key("/server/x.py") == "server/x.py"
    # A line and column in a file are the file; a number after another name stays.
    assert identifier_key("server/x.py:469:3") == "server/x.py"
    assert identifier_key("x.py:12") == "x.py"
    assert identifier_key("commit:123") == "commit:123"
    assert identifier_key("ghcr.io/acme/api:16") == "ghcr.io/acme/api:16"
    # A URL's scheme folds to http; its port stays.
    assert (
        identifier_key("https://x.com/a/") == identifier_key("http://x.com/a") == "http://x.com/a"
    )
    assert identifier_key("http://x.com:8080") == "http://x.com:8080"
    # A top-level `a/` directory is not a diff prefix.
    assert identifier_key("a/c.py") == "a/c.py"
    assert identifier_key("docs/") == "docs"
    assert len({identifier_key(t) for t in ("foo/bar.py", "foo_bar.py", "foobar.py")}) == 3


@pytest.mark.parametrize(
    ("mention", "candidate", "canonical", "strategy"),
    [
        # The score gates alone merge these above 0.95; they name different things.
        (
            "server/memory/app/decisions.py",
            "server/memory/app/decision.py",
            "server/memory/app/decisions.py",
            "self",
        ),
        ("paymentserror", "paymenterror", "paymentserror", "self"),
        ("https://example.com/a/b", "https://example.com/a/c", "https://example.com/a/b", "self"),
        ("foo/bar.py", "foo_bar.py", "foo/bar.py", "self"),
        ("release-notes-1.4.md", "release-notes-1.5.md", "release-notes-1.4.md", "self"),
        ("windows 10", "windows 1.0", "windows 10", "self"),
        ("borealis-e11", "borealis-e1", "borealis-e11", "self"),
        ("server/x.py", "server/x.pyi", "server/x.py", "self"),
        ("frontend/src/config.js", "frontend/src/config.json", "frontend/src/config.js", "self"),
        ("data/train.json", "data/train.jsonl", "data/train.json", "self"),
        ("/var/log/app.log", "/var/log/app.log.1", "/var/log/app.log", "self"),
        (f"commit:{SHA}", f"commit:{SHA[:-1]}3", f"commit:{SHA}", "self"),
        (
            "/home/dev/project/src/components/x",
            "/home/dev/project/src/components",
            "/home/dev/project/src/components/x",
            "self",
        ),
        # The score gates alone keep these apart too.
        ("shard-13", "shard-12", "shard-13", "self"),
        ("shard-1", "shard-12", "shard-1", "self"),
        ("x.test.t", "x.tsx", "x.test.t", "self"),
        ("checkpoint-0047", "checkpoint-0044", "checkpoint-0047", "self"),
        ("run-2026-03-02.log", "run-2026-03-01.log", "run-2026-03-02.log", "self"),
        ("v1.2.3", "v1.2.4", "v1.2.3", "self"),
        ("server/x.py", "server/y.py", "server/x.py", "self"),
        ("ipv4", "ipv6", "ipv4", "self"),
        ("python 3.11", "python 3.12", "python 3.11", "self"),
        ("c.py", "a/c.py", "c.py", "self"),
        ("ghcr.io/acme/api:16", "ghcr.io/acme/api:15", "ghcr.io/acme/api:16", "self"),
        # Spellings of one identifier merge at any score.
        ("a/server/x.py", "server/x.py", "server/x.py", "fuzzy"),
        ("/server/x.py", "server/x.py", "server/x.py", "fuzzy"),
        ("./server/x.py", "server/x.py", "server/x.py", "fuzzy"),
        ("src/app/x.py:469", "src/app/x.py", "src/app/x.py", "fuzzy"),
        ("server/x.py:469", "server/x.py", "server/x.py", "fuzzy"),
        ("x.py:12", "x.py", "x.py", "fuzzy"),
        ("https://example.com/docs", "http://example.com/docs", "http://example.com/docs", "fuzzy"),
        # Plain names keep merging as before.
        ("billing-service", "billing service", "billing service", "fuzzy"),
        ("Billing_Service", "billing service", "billing service", "fuzzy"),
        ("white water rafting", "whitewater rafting", "whitewater rafting", "fuzzy"),
        ("naomi aldermann", "naomi alderman", "naomi alderman", "fuzzy"),
        ("ci/cd", "ci-cd", "ci-cd", "fuzzy"),
        ("node js", "node.js", "node.js", "fuzzy"),
        ("d3js", "d3.js", "d3.js", "fuzzy"),
        ("2024-01-05", "2024/01/05", "2024/01/05", "fuzzy"),
        ("error: the builds failed", "error: the build failed", "error: the build failed", "fuzzy"),
        # A name cut at a length cap is the same file; a longer number is not.
        (
            "/home/dev/project/src/widget.test.m",
            "/home/dev/project/src/widget.test.mjs",
            "/home/dev/project/src/widget.test.mjs",
            "fuzzy",
        ),
        ("/srv/data/cella", "/srv/data/cellar", "/srv/data/cellar", "fuzzy"),
        # Error names ignore separators.
        ("valueerror", "value_error", "value_error", "fuzzy"),
        ("valueerror", "value error", "value error", "fuzzy"),
    ],
)
def test_choose_canonical_candidate_gates_identifiers(
    mention: str, candidate: str, canonical: str, strategy: str
) -> None:
    decision = choose_canonical_candidate(mention, [candidate])
    assert (decision.canonical_text, decision.strategy) == (
        canonical_entity_text(canonical),
        strategy,
    )


@pytest.mark.parametrize(
    ("a", "b", "mismatch"),
    [
        ("/tmp/semantic-repair", "/tmp/semantic-repair-v3", True),
        ("/tmp/pr26-merge", "/tmp/pr26-merge4", True),
        ("/tmp/run-20261118t2311", "/tmp/run-20261118t2311-v2", True),
        # A longer number is not a cut, with or without more after it.
        ("/tmp/build1", "/tmp/build12-old", True),
        # A cut at a separator is still a cut of the longer name.
        ("/tmp/claude-", "/tmp/claude-1", False),
        ("/tmp/recheck-", "/tmp/recheck-20", False),
        ("/srv/data/cella", "/srv/data/cellar", False),
    ],
)
def test_a_numbered_sibling_is_not_a_cut_name(a: str, b: str, mismatch: bool) -> None:
    assert identifier_mismatch(a, b) is mismatch


def test_identity_merge_needs_the_same_kind_and_an_equal_key() -> None:
    # `src/components/x.tsx` keeps a refusal away, but only an equal key merges unasked.
    assert not identifier_mismatch("components/x.tsx", "src/components/x.tsx")
    decision = choose_canonical_candidate("b/docs/a.md", ["docs/a.md", "docs/b.md"])
    assert (decision.canonical_text, decision.strategy, decision.confidence) == (
        "docs/a.md",
        "fuzzy",
        1.0,
    )
    # Of the spellings stored apart, the plain one takes the join.
    decision = choose_canonical_candidate(
        "server/x.py:469", ["/server/x.py", "a/server/x.py", "server/x.py"]
    )
    assert decision == EntityResolutionDecision("server/x.py:469", "server/x.py", 1.0, "fuzzy")
    # A diff prefix on a directory without a file extension: two kinds, no identity
    # merge, and the score (0.93) keeps them apart.
    decision = choose_canonical_candidate("a/docs/api", ["docs/api"])
    assert (decision.canonical_text, decision.strategy) == ("a/docs/api", "self")
