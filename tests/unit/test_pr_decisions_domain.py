"""A repository's PR decision switches as stored (`server.code.domain.pr_decisions`): the
row's value and detail, the switches after a call, the offers sentence per forge, and the
read-back sentence with the reasons read-back cannot take effect."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime

import pytest

from server.code.domain import pr_decisions as pd
from server.code.domain.index.repos import RepoConfig
from server.settings import settings

T0 = datetime(2026, 3, 1, 12, 0, 0)
T1 = datetime(2026, 3, 2, 12, 0, 0)


def test_parse_defaults_and_bad_detail() -> None:
    """Fails when no row reads other than the defaults, or a detail that does not parse
    turns read-back on or loses the offers switch the value holds."""
    assert pd.parse(None, None) == pd.DEFAULT
    assert pd.DEFAULT.offers is True and pd.DEFAULT.read_back is False
    off = pd.parse("off", "{")
    assert (off.offers, off.read_back, off.read_back_since) == (False, False, None)
    assert pd.parse("on", '["read_back"]') == pd.DEFAULT
    assert pd.parse("on", "") == pd.DEFAULT
    # read_back is on only for a JSON true: a since without it is not kept
    got = pd.parse(
        "on", json.dumps({"read_back": "yes", "read_back_since": "2026-03-01T12:00:00Z"})
    )
    assert (got.read_back, got.read_back_since) == (False, None)


def test_switched_sets_since_on_turn_on_only() -> None:
    """Fails when `read_back_since` moves while read-back stays on, stays set once it is
    off, or an offers call touches read-back."""
    on = pd.switched(pd.DEFAULT, None, True, now=T0)
    assert (on.read_back, on.read_back_since, on.set_at) == (True, T0, T0)
    still = pd.switched(on, None, True, now=T1)
    assert (still.read_back_since, still.set_at) == (T0, T1)
    off = pd.switched(still, None, False, now=T1)
    assert (off.read_back, off.read_back_since) == (False, None)
    offers_only = pd.switched(on, False, None, now=T1)
    assert (offers_only.offers, offers_only.read_back, offers_only.read_back_since) == (
        False,
        True,
        T0,
    )
    assert pd.same_switches(on, still) and not pd.same_switches(on, offers_only)
    # what is written reads back as written
    assert pd.parse("off", pd.detail_of(offers_only)) == offers_only


def test_switch_detail_names_no_person() -> None:
    """Fails when the stored row holds anything beyond the switches and their times: who
    set them is the op's audit row."""
    detail = json.loads(pd.detail_of(pd.switched(pd.DEFAULT, False, None, now=T0)))
    assert set(detail) == {"offers", "read_back", "read_back_since", "set_at"}
    assert detail == {
        "offers": False,
        "read_back": False,
        "read_back_since": None,
        "set_at": "2026-03-01T12:00:00.000Z",
    }
    assert {f.name for f in dataclasses.fields(pd.PrDecisionsState)} == {
        "offers",
        "read_back",
        "read_back_since",
        "set_at",
    }


def test_offers_sentence_per_forge() -> None:
    """Fails when the sentence the card shows differs from the product's wording, or a
    repository whose PRs are not on GitHub is told about gh."""
    gh = (
        "Coding agents with the Loom plugin are offered a decisions block for PRs opened in "
        "acme/shop, and loom pr decisions prints one; a person or agent applies it with gh. "
        "Off: agents get no offer and loom pr decisions prints no block for acme/shop's PRs."
    )
    paste = (
        "loom pr decisions prints a decisions block to paste into PR descriptions in "
        "acme/shop. Off: it prints none."
    )
    assert pd.offers_sentence("acme/shop", "github") == gh
    assert pd.offers_sentence("acme/shop", "forgejo") == paste
    assert pd.offers_sentence("acme/shop", "") == paste


def test_repo_name_drops_a_forgejo_host() -> None:
    def cfg(repo: str) -> RepoConfig:
        return RepoConfig(
            org="acme",
            namespace="code-shop",
            repo=repo,
            git_dir="/tmp/x",
            git_remote="",
            git_branch="main",
            path_prefixes=("",),
            github_token="",
        )

    assert pd.repo_name(cfg("acme/shop")) == "acme/shop"
    assert pd.repo_name(cfg("git.example.com/acme/shop")) == "acme/shop"


def _entry(remote: str, *, source: str = "", forge: str = "") -> RepoConfig:
    return RepoConfig(
        org="acme",
        namespace="code-shop",
        repo="acme/shop",
        git_dir="/tmp/x",
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source=source,
        forge=forge,
    )


def test_read_back_sentence_cap_wordings() -> None:
    """Fails when the read-back sentence differs from the product's wording for a trunk
    with a cost cap, with none, or whose cap could not be read."""
    head = "Reads the description of each PR merged from now on with the namespace's model ("
    tail = (
        ") and writes the decisions it finds as undecided decisions on acme/shop, citing the "
        "PR; coding agents are shown them before editing the PR's files, labelled undecided "
        "until a maintainer decides them; deleting one stops it; nothing is written to the forge."
    )
    for capped, limits in (
        (True, "at most 200 PRs a day, within acme/shop's daily cost cap"),
        (False, "at most 200 PRs a day; acme/shop has no daily cost cap"),
        (None, "at most 200 PRs a day"),
    ):
        got = pd.read_back_sentence("acme/shop", per_day=200, capped=capped)
        assert got == head + limits + tail, capped


def test_read_back_causes_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a cause that holds is hidden behind an earlier one, the order changes, or
    a self-service entry is said to wait for its first index."""
    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    gitlab = _entry("https://gitlab.com/acme/shop.git", source="registry")
    assert pd.read_back_causes(gitlab, has_head=False, model_ok=False) == [
        "forge_unsupported",
        "pr_history_off",
        "no_model",
    ]
    configured = _entry("https://github.com/acme/shop.git")
    assert pd.read_back_causes(configured, has_head=False, model_ok=False) == [
        "pr_history_off",
        "awaiting_first_index",
        "no_model",
    ]
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    assert pd.read_back_causes(configured, has_head=True, model_ok=True) == []
    forgejo = _entry("https://git.example.com/acme/shop.git", forge="forgejo")
    assert pd.read_back_causes(forgejo, has_head=True, model_ok=True) == []


def test_cause_lines_word_for_word() -> None:
    """Fails when a line the card shows differs from the product's wording."""
    assert pd.cause_line("forge_unsupported", "git.example.com") == (
        "Not reading: Loom reads no pull requests from git.example.com."
    )
    assert pd.cause_line("pr_history_off", "github.com") == (
        "Not reading: PR history is off on this server; an operator turns it on "
        "(LOOM_CODE_PR_HISTORY_ENABLED)."
    )
    assert pd.cause_line("no_model", "github.com") == (
        "Not reading: no model is configured; an operator configures one."
    )
    assert pd.cause_line("awaiting_first_index", "github.com") == (
        "Not reading: its first index has not finished."
    )
