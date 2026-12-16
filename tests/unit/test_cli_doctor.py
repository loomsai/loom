"""Tests for `loom doctor` (server/cli/doctor.py _cmd_doctor).

The doctor's live checks: Python version, settings load, JWT secret,
ClickHouse reachability and LLM provider resolution.
Each check runs independently — a failure on one doesn't abort the
report. Exit code 0 iff every check passed.
"""

from __future__ import annotations

import argparse
import json
import re
from typing import Any

import pytest


def test_a_failing_code_tier_is_a_doctor_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.cli import doctor

    row = {
        "org": "o",
        "namespace": "code-x",
        "tier": "clang",
        "kind": "credential",
        "reason": "no credential",
        "repo": "o/x",
        "branch": "main",
        "error": "fatal: could not read Username",
        "restricted": True,  # the host's own view names it all the same
        "since": "2026-01-01T00:00:00+00:00",
        "failed_passes": 4,
        "lag_commits": 12,
        "fix": "Set the token.",
        "severity": "warn",
    }
    monkeypatch.setattr(doctor, "_doctor_tier_failures", lambda: (row,))
    lines = doctor._problem_checks(doctor._doctor_problems())
    name, grade, detail = next(line for line in lines if line[0] == "problem:code_tier_failing")
    assert grade == doctor.WARN
    # the operator's view names the entry and its error
    assert (
        "o/x@main (o/code-x) clang: no credential, 4 failed passes since "
        '2026-01-01T00:00:00+00:00, at least 12 commits behind — "fatal: could not read Username"'
    ) in detail
    assert "Fix: Set the token." in detail


def test_out_of_date_gaps_are_optional_pass_lines_naming_repositories_and_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The doctor grades `info` as PASS; the detail starts `(optional) ` so a line that
    starts `unavailable:` does not read as working, and only the operator runs it, so it
    names the repositories and forge hosts and its fix is `set …`."""
    from server.cli import doctor
    from server.memory.app import event_coverage_gaps

    rows = (
        {
            "cause": "forge_unsupported",
            "word": "unavailable",
            "reason": "{host} remotes have no PR history in Loom",
            "hosts": ("git.example.internal",),
            "setting": "",
            "action": "nothing to do",
            "names": ("git.example.internal/o/u",),
        },
        {
            "cause": "pr_history_off",
            "word": "unavailable",
            "reason": "PR history is off",
            "hosts": (),
            "setting": "LOOM_CODE_PR_HISTORY_ENABLED=true",
            "action": "",
            "names": ("github.com/o/r",),
        },
    )
    monkeypatch.setattr(doctor, "_doctor_tier_failures", lambda: None)
    monkeypatch.setattr(event_coverage_gaps, "gaps", lambda: rows)
    lines = {
        name: (grade, detail)
        for name, grade, detail in doctor._problem_checks(doctor._doctor_problems())
    }
    assert lines["problem:out_of_date_checks_pr_history_off"] == (
        doctor.PASS,
        "(optional) unavailable: out-of-date checks — 1 repository whose memories name a PR or "
        "issue: PR history is off (github.com/o/r) Fix: set LOOM_CODE_PR_HISTORY_ENABLED=true",
    )
    assert lines["problem:out_of_date_checks_forge_unsupported"] == (
        doctor.PASS,
        "(optional) unavailable: out-of-date checks — 1 repository whose memories name a PR or "
        "issue: git.example.internal remotes have no PR history in Loom "
        "(git.example.internal/o/u) Fix: nothing to do",
    )


@pytest.mark.parametrize(
    ("repo", "required", "listed"),
    [
        ("", False, []),  # the default deployment: memory only
        ("acme/widget", False, ["repo_jobs_unsandboxed", "repo_sandbox_layout_refused"]),
        ("", True, ["repo_jobs_unsandboxed", "repo_sandbox_layout_refused"]),
    ],
    ids=["no-repository", "a-repository", "sandbox-required"],
)
def test_the_sandbox_is_a_doctor_problem_only_where_a_repository_job_is_owed(
    monkeypatch: pytest.MonkeyPatch, repo: str, required: bool, listed: list[str]
) -> None:
    from server.cli import doctor
    from server.code.app.index import sandbox
    from server.settings import settings

    monkeypatch.setattr(settings, "code_ingest_enabled", True)
    monkeypatch.setattr(settings, "code_sandbox_required", required)
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    monkeypatch.setattr(settings, "code_repos_json", "")
    monkeypatch.setattr(settings, "code_repo", repo)
    monkeypatch.setattr(settings, "code_org", "acme")
    monkeypatch.setattr(settings, "code_namespace", "code-widget")
    monkeypatch.setattr(sandbox, "_available", False)  # probed: no sandbox on this host
    monkeypatch.setattr(sandbox, "layout_refusal", lambda: "sandbox: /x is inside")
    monkeypatch.setattr(doctor, "_doctor_tier_failures", lambda: None)

    lines = doctor._problem_checks(doctor._doctor_problems())

    names = sorted(name.removeprefix("problem:") for name, _, _ in lines if "sandbox" in name)
    assert names == listed


def test_doctor_reports_jwt_secret_status(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """jwt_secret PASS when settings.jwt_secret is non-empty; FAIL when
    empty. The user-facing message is actionable."""
    from server.settings import settings

    monkeypatch.setattr(settings, "jwt_secret", "")
    monkeypatch.setattr("httpx.Client", _failing_httpx_client)

    from server.cli.doctor import _cmd_doctor

    _cmd_doctor(argparse.Namespace())
    out = capsys.readouterr().out
    assert "[FAIL]  jwt_secret" in out
    assert "LOOM_JWT_SECRET" in out
    assert "mint-token" in out  # the actionable hint


def test_doctor_skips_ch_when_host_unset(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """settings_load FAILs if ch_host is empty; the CH probe must NOT
    fire (no point hitting localhost when the operator didn't tell us
    where CH is)."""
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_host", "")
    monkeypatch.setattr("httpx.Client", _failing_httpx_client)

    from server.cli.doctor import _cmd_doctor

    rc = _cmd_doctor(argparse.Namespace())
    out = capsys.readouterr().out
    assert "[FAIL]  settings_load" in out
    assert "LOOM_CH_HOST is empty" in out
    # CH check should report "skipped" rather than spuriously failing
    assert "skipped" in out
    assert rc == 1


def test_doctor_exit_code_0_when_all_pass(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every check passes → exit code 0."""
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_host", "ch.example.com")
    monkeypatch.setattr(settings, "ch_port", 8443)
    monkeypatch.setattr(settings, "jwt_secret", "test-secret")
    monkeypatch.setattr("httpx.Client", _passing_httpx_client)
    _session_search_reads(monkeypatch, _SessionPartsCH())

    from server.cli.doctor import _cmd_doctor

    rc = _cmd_doctor(argparse.Namespace())
    out = capsys.readouterr().out
    assert "[PASS]  clickhouse_preflight" in out
    assert rc == 0
    assert re.search(r"All \d+ checks passed\.", out), out


def test_doctor_exit_code_1_when_any_fail(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any check fails → exit code 1, with a 'N check(s) failed' summary."""
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_host", "ch.example.com")
    monkeypatch.setattr(settings, "jwt_secret", "test-secret")
    monkeypatch.setattr("httpx.Client", _failing_httpx_client)

    from server.cli.doctor import _cmd_doctor

    rc = _cmd_doctor(argparse.Namespace())
    out = capsys.readouterr().out
    assert rc == 1
    assert "check(s) failed" in out


class _SessionPartsCH:
    """The doctor's ClickHouse client: each session-search probe keeps `lacking` parts
    past its text index, or fails."""

    def __init__(self, lacking: int = 0, *, fails: bool = False) -> None:
        self.lacking, self.fails = lacking, fails

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if self.fails:
            raise RuntimeError("EXPLAIN is not allowed")
        index = "content_lc_text" if "memory_evidence" in sql else "content_text"
        skip = {"Type": "Skip", "Name": index, "Selected Parts": self.lacking}
        plan = [{"Plan": {"Node Type": "ReadFromMergeTree", "Indexes": [skip]}}]
        return [{"explain": json.dumps(plan)}]


def _session_search_reads(
    monkeypatch: pytest.MonkeyPatch, ch: _SessionPartsCH, *, refused: bool = False
) -> None:
    """The doctor's session-search read goes to `ch`, connected without a server, or is
    refused at connect; the extraction worker is on and the embedder is real."""
    from server.cli import doctor
    from server.core import ch as ch_module
    from server.embedding import embedder
    from server.settings import settings

    async def connect(*_a: Any, **_k: Any) -> None:
        if refused:
            raise ConnectionRefusedError("refused")

    async def disconnect(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(doctor, "connect_declared", connect)
    monkeypatch.setattr(doctor, "disconnect", disconnect)
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    monkeypatch.setattr(embedder, "embedder_is_fake", lambda: False)


def test_the_doctor_prints_each_session_search_gap_with_its_fix(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `loom doctor` leaves out a gap in past-session search that `ops.health`
    reports (the extraction worker off, old parts without the text indexes), prints one
    without its fix, or grades one other than WARN."""
    from server.cli.doctor import _cmd_doctor
    from server.insights.app.ops import SESSION_BUILD_COMMANDS
    from server.knowledge.domain.session_refs import GAP_EXTRACTION_OFF
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_host", "ch.example.com")
    monkeypatch.setattr(settings, "jwt_secret", "test-secret")
    monkeypatch.setattr("httpx.Client", _passing_httpx_client)
    _session_search_reads(monkeypatch, _SessionPartsCH(lacking=2))
    monkeypatch.setattr(settings, "extraction_queue_enabled", False)

    _cmd_doctor(argparse.Namespace(json=True))
    checks = json.loads(capsys.readouterr().out)["checks"]
    worker, parts = (c for c in checks if c["name"] == "session_search")
    assert worker == {
        "name": "session_search",
        "grade": "WARN",
        "detail": f"{GAP_EXTRACTION_OFF} Fix: set LOOM_EXTRACTION_QUEUE_ENABLED=true",
    }
    assert parts["grade"] == "WARN"
    assert parts["detail"].startswith("partial: session word search — 4 old parts not indexed")
    assert all(f"{command}" in parts["detail"] for command in SESSION_BUILD_COMMANDS)


def test_session_search_with_no_gap_is_one_pass_line_and_an_unread_one_a_warn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a deployment with every part of session search prints anything but
    one PASS line, or when parts the doctor cannot read, or a ClickHouse that refuses
    the connection, fail the doctor's exit code or crash it."""
    from server.cli import doctor

    _session_search_reads(monkeypatch, _SessionPartsCH())
    assert doctor._doctor_session_search_checks() == [
        (
            "session_search",
            doctor.PASS,
            "session search reads recorded and kept turns by words and by meaning",
        )
    ]
    _session_search_reads(monkeypatch, _SessionPartsCH(fails=True))
    [(name, grade, detail)] = doctor._doctor_session_search_checks()
    assert (name, grade) == ("session_search", doctor.WARN)
    assert "Fix: check SELECT on loom.conversations, loom.memory_evidence" in detail
    _session_search_reads(monkeypatch, _SessionPartsCH(), refused=True)
    assert doctor._doctor_session_search_checks() == [
        ("session_search", doctor.WARN, "not checked: ConnectionRefusedError: refused")
    ]


# ----------------------------------------------------------------------
# httpx stubs
# ----------------------------------------------------------------------


class _FailingHTTPXClient:
    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def get(self, *a, **kw):
        raise RuntimeError("synthetic httpx failure")


class _PassingHTTPXResponse:
    status_code = 200


class _PassingHTTPXClient:
    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def get(self, *a, **kw):
        return _PassingHTTPXResponse()


def _failing_httpx_client(*a, **kw):
    return _FailingHTTPXClient()


def _passing_httpx_client(*a, **kw):
    return _PassingHTTPXClient()


@pytest.mark.parametrize(
    ("secure", "port", "password", "want"),
    [
        (None, 8443, "pw", ("https://h:8443", ("u", "pw"))),
        (None, 8123, "", ("http://h:8123", None)),
        (True, 8123, "pw", ("https://h:8123", ("u", "pw"))),
        (False, 8443, "", ("http://h:8443", None)),
    ],
)
def test_the_doctor_probes_and_queries_one_resolved_endpoint(
    secure: bool | None, port: int, password: str, want: tuple[str, tuple[str, str] | None]
) -> None:
    from types import SimpleNamespace

    from server.cli import doctor

    s = SimpleNamespace(
        ch_secure=secure, ch_port=port, ch_host="h", ch_user="u", ch_password=password
    )
    assert doctor._doctor_ch_endpoint(s) == want


def test_doctor_reports_a_reachable_bind_without_safeguards(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr("httpx.Client", _failing_httpx_client)
    from server.cli.doctor import _cmd_doctor

    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(settings, "bind_host", "127.0.0.1")
    _cmd_doctor(argparse.Namespace())
    assert "problem:public_base_url_missing" not in capsys.readouterr().out

    monkeypatch.setattr(settings, "bind_host", "0.0.0.0")
    _cmd_doctor(argparse.Namespace())
    assert "problem:public_base_url_missing" in capsys.readouterr().out
