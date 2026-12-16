"""`code_tier_env_passthrough` names the worker variables a compiler tier forwards into
the harness and dependency-install environment of an operator's entry. A self-registered
entry gets none: an org member chose its repository, whose files would read them. A
forwarded value the job prints is masked before the server logs or records its output."""

from __future__ import annotations

import base64
import itertools
import logging
import os
import random
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote, quote_plus

import pytest

from server.code.app import index_status
from server.code.app.index import (
    compiler_tier,
    output_mask,
    sandbox,
    scip_full,
    typescript_dependencies,
)
from server.code.app.index import tier_health as recorder
from server.code.domain.index import tier_health
from server.code.workers import scip_delta as code_scip_delta
from server.code.workers import scip_ts_delta
from tests.unit.code_fixtures import repo_config
from tests.unit.git_repo import git


def test_nothing_is_forwarded_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NPM_TOKEN", "t0k")
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "")
    assert compiler_tier.passthrough_env(repo_config()) == {}


def test_only_the_named_variables_that_are_set_are_forwarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NPM_TOKEN", "t0k")
    monkeypatch.setenv("YARN_NPM_AUTH_TOKEN", "y4rn")
    monkeypatch.setenv("OTHER_TOKEN", "nope")
    monkeypatch.delenv("UNSET_VARIABLE", raising=False)
    monkeypatch.setattr(
        compiler_tier.settings,
        "code_tier_env_passthrough",
        " NPM_TOKEN, ,YARN_NPM_AUTH_TOKEN,UNSET_VARIABLE,",
    )
    assert compiler_tier.passthrough_env(repo_config()) == {
        "NPM_TOKEN": "t0k",
        "YARN_NPM_AUTH_TOKEN": "y4rn",
    }


def test_a_self_registered_entry_gets_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NPM_TOKEN", "t0k")
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    assert compiler_tier.passthrough_env(repo_config(source="config")) == {"NPM_TOKEN": "t0k"}
    assert compiler_tier.passthrough_env(repo_config(source="registry")) == {}


async def test_the_full_index_harness_forwards_them_and_keeps_its_own_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NPM_TOKEN", "t0k")
    monkeypatch.setenv("OTHER_TOKEN", "nope")
    monkeypatch.setenv("PATH", "/somewhere/else")
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN,PATH")
    run = AsyncMock(return_value=(0, ""))
    monkeypatch.setattr(compiler_tier, "run_harness", run)
    await scip_full.run_full_harness(
        tmp_path, tmp_path / "scip-clang", tmp_path / "delta.json", cfg=repo_config(), timeout_s=1
    )
    env = run.await_args.args[3]
    assert env["NPM_TOKEN"] == "t0k"
    assert "OTHER_TOKEN" not in env
    assert env["PATH"] == "/usr/bin:/bin:/usr/local/bin"
    await scip_full.run_full_harness(
        tmp_path,
        tmp_path / "scip-clang",
        tmp_path / "delta.json",
        cfg=repo_config(source="registry"),
        timeout_s=1,
    )
    assert "NPM_TOKEN" not in run.await_args.args[3]


class _Repo:
    async def get_state(self, org: str, ns: str, key: str) -> str:
        return {"git_head": "b" * 40, "scip_commit": "a" * 40}.get(key, "")


async def _cpp_delta_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> dict[str, str]:
    """The environment the C++ delta tier hands its harness for an entry from `source`."""
    git(tmp_path, "init", "-q")
    clang = tmp_path / "scip-clang"
    clang.write_text("")
    monkeypatch.setattr(code_scip_delta.settings, "code_scip_clang_path", str(clang))
    # the clang worker moves its checkout through `scip_full.move_checkout`, which
    # calls the tier helper; the worker no longer holds `git` itself
    monkeypatch.setattr(code_scip_delta, "move_checkout", AsyncMock(return_value=None))
    monkeypatch.setenv("NPM_TOKEN", "t0k")
    monkeypatch.setenv("OTHER_TOKEN", "nope")
    monkeypatch.setattr(code_scip_delta.settings, "code_tier_env_passthrough", "NPM_TOKEN,PYTHON")
    run = AsyncMock(return_value=(1, "stop", output_mask.Unmasked(b"stop")))
    monkeypatch.setattr(code_scip_delta, "run_harness", run)
    monkeypatch.setenv("PYTHON", "/not/the/tiers/python")
    cfg = repo_config(
        org="o",
        namespace="ns",
        scip_checkout_dir=str(tmp_path),
        git_dir=str(tmp_path),
        source=source,
    )
    repo: Any = _Repo()
    with pytest.raises(Exception):  # noqa: B017 — the stub harness fails; only its env is read
        await code_scip_delta._run_repo(repo, cfg, code_scip_delta.CodeScipDeltaResult())
    env: dict[str, str] = run.await_args.args[3]
    return env


async def test_the_cpp_delta_harness_forwards_them_and_keeps_its_own_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await _cpp_delta_env(tmp_path, monkeypatch, "config")
    assert env["NPM_TOKEN"] == "t0k"
    assert "OTHER_TOKEN" not in env
    assert env["PYTHON"] != "/not/the/tiers/python"


async def test_the_cpp_delta_harness_gives_a_self_registered_entry_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await _cpp_delta_env(tmp_path, monkeypatch, "registry")
    assert "NPM_TOKEN" not in env


# A forwarded value no credential pattern of the tier-health redactor knows.
_FORWARDED = "plain-forwarded-value-4f9c2"


class _StateRepo:
    """The entry's state rows, as `tier_health.record` reads and writes them."""

    def __init__(self) -> None:
        self.state: dict[str, str] = {}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str, *, detail: str = "") -> None:
        self.state[key] = value


def _printing_tool(directory: Path, name: str) -> Path:
    """An executable that prints the forwarded value inside a line and fails."""
    directory.mkdir(exist_ok=True)
    tool = directory / name
    tool.write_text('#!/bin/sh\necho "npm error 401 Unauthorized, token $NPM_TOKEN"\nexit 1\n')
    tool.chmod(0o755)
    return tool


# A token, a short password a registry with Basic authentication accepts, and a
# two-letter one.
_VALUES = {"token": _FORWARDED, "short password": "hunter2", "two letters": "pw"}


@pytest.mark.parametrize("kind", sorted(_VALUES))
async def test_a_forwarded_value_the_installer_prints_is_in_no_log_record_or_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    value = _VALUES[kind]
    monkeypatch.setenv("NPM_TOKEN", value)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    (checkout / "package.json").write_text('{"name":"smoke","version":"1.0.0"}')
    (checkout / "package-lock.json").write_text("{}")
    tools = _printing_tool(tmp_path / "bin", "npm").parent
    env = {
        **compiler_tier.passthrough_env(repo_config()),
        "PATH": f"{tools}:{os.defpath}",
        "HOME": str(tmp_path),
    }
    repo: Any = _StateRepo()
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as failed:
        await typescript_dependencies.prepare_dependencies(checkout, (), env)
    await recorder.record(repo, "o", "ns", scip_ts_delta.PRODUCER, failed.value)
    stored = repo.state[tier_health.state_key(scip_ts_delta.PRODUCER)]
    state = {key: {"value": value} for key, value in repo.state.items()}
    status = index_status.tier_health_rows(state, {})
    shown = "401 Unauthorized, token"
    if len(value) < 3:  # too short to mask: the output is withheld
        shown = "output withheld: a forwarded value is too short to mask reliably"
    assert shown in caplog.text and shown in stored
    assert [row.tier for row in status] == [scip_ts_delta.PRODUCER]
    for seen in (caplog.text, stored, status[0].error):
        assert value not in seen


# Passwords of one and two bytes: inside a Basic pair such a password decides at most
# two base64 characters, which any base64 text holds.
_SHORT = {"one byte": "Q", "two bytes": "k9"}


@pytest.mark.parametrize("kind", sorted(_SHORT))
async def test_an_installer_that_prints_a_short_value_in_a_basic_pair_has_its_output_withheld(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    """No spelling of the password covers the pair, so the job's output is withheld
    whole; the failure's kind is still read from the output as printed."""
    value = _SHORT[kind]
    pair = base64.b64encode(f"ci-bot:{value}".encode()).decode()
    monkeypatch.setenv("NPM_TOKEN", value)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    (checkout / "package.json").write_text('{"name":"smoke","version":"1.0.0"}')
    (checkout / "package-lock.json").write_text("{}")
    tools = tmp_path / "bin"
    tools.mkdir()
    npm = tools / "npm"
    npm.write_text(
        "#!/bin/sh\n"
        f'echo "npm error Authentication failed, authorization: Basic {pair}"\n'
        f'echo "Basic {pair}" >&2\n'
        "exit 1\n"
    )
    npm.chmod(0o755)
    env = {
        **compiler_tier.passthrough_env(repo_config()),
        "PATH": f"{tools}:{os.defpath}",
        "HOME": str(tmp_path),
    }
    repo: Any = _StateRepo()
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as failed:
        await typescript_dependencies.prepare_dependencies(checkout, (), env)
    await recorder.record(repo, "o", "ns", scip_ts_delta.PRODUCER, failed.value)
    stored = repo.state[tier_health.state_key(scip_ts_delta.PRODUCER)]
    record = tier_health.parse("x", stored)
    state = {key: {"value": value} for key, value in repo.state.items()}
    status = index_status.tier_health_rows(state, {})
    assert record is not None and record.kind == "credential"
    withheld = "output withheld: a forwarded value is too short to mask reliably"
    for seen in (caplog.text, stored, status[0].error, str(failed.value)):
        assert pair[:-1] not in seen and "authorization: Basic" not in seen
        assert withheld in seen


@pytest.mark.parametrize("value", sorted(_SHORT.values()))
async def test_a_job_that_carries_a_short_value_gives_out_only_the_withheld_text(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    pair = base64.b64encode(f"ci-bot:{value}".encode())
    line = b"skip ./svc: go mod download failed: Basic " + pair + b"\n"
    monkeypatch.setattr(sandbox, "sandbox_available", lambda: True)
    monkeypatch.setattr(
        sandbox,
        "run_sandboxed",
        AsyncMock(return_value=sandbox.JobResult(0, line, b"Basic " + pair)),
    )
    done = await sandbox.run_job(
        ["go", "mod", "download"], env={"NPM_TOKEN": value}, timeout_s=1, forwarded=(value,)
    )
    withheld = sandbox.FORWARDED_WITHHELD
    assert (done.stdout, done.stderr) == (withheld, withheld)
    printed = done.printed()
    assert printed.masked() == withheld
    assert printed.module_failures() == ([withheld.decode()], [])
    assert printed.kind("", chars=2000) == "module"
    assert not output_mask.maskable(value) and output_mask.maskable("p@s")


async def test_a_forwarded_value_a_compiler_harness_prints_is_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NPM_TOKEN", _FORWARDED)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    harness = _printing_tool(tmp_path / "harness", "run.sh")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    env = {**compiler_tier.passthrough_env(repo_config()), "PATH": os.defpath}
    returncode, output, _ = await compiler_tier.run_harness(
        harness, checkout, [], env, out_dir=out_dir, timeout_s=60, readonly=[harness.parent]
    )
    assert returncode == 1 and "401 Unauthorized, token" in output
    assert _FORWARDED not in output


async def test_a_sandboxed_job_is_masked_as_well(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NPM_TOKEN", _FORWARDED)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    printed = f"npm error 401 Unauthorized, token {_FORWARDED}\n".encode()
    monkeypatch.setattr(sandbox, "sandbox_available", lambda: True)
    monkeypatch.setattr(
        sandbox, "run_sandboxed", AsyncMock(return_value=sandbox.JobResult(1, printed, b""))
    )
    done = await sandbox.run_job(
        ["npm", "ci"],
        env={"NPM_TOKEN": _FORWARDED},
        timeout_s=1,
        merge_stderr=True,
        forwarded=(_FORWARDED,),
    )
    assert done.stdout == b"npm error 401 Unauthorized, token " + sandbox.FORWARDED_MASK + b"\n"


def test_only_the_worker_values_of_named_variables_are_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NPM_TOKEN", _FORWARDED)
    monkeypatch.setenv("SHORT_TOKEN", "1234567")
    monkeypatch.setenv("EMPTY_TOKEN", "")
    monkeypatch.setenv("PATH", "/the/workers/own/path")
    monkeypatch.setenv("OTHER_TOKEN", "not-a-named-variable")
    monkeypatch.setattr(
        compiler_tier.settings,
        "code_tier_env_passthrough",
        "NPM_TOKEN,SHORT_TOKEN,EMPTY_TOKEN,PATH",
    )
    env = {
        "NPM_TOKEN": _FORWARDED,
        "SHORT_TOKEN": "1234567",  # a short value is forwarded, so it is masked
        "EMPTY_TOKEN": "",  # an empty one masks nothing
        "PATH": "/usr/bin:/bin",  # the tier's own value, not the worker's
        "OTHER_TOKEN": "not-a-named-variable",
    }
    assert compiler_tier.forwarded_values(env) == ("1234567", _FORWARDED)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "")
    assert compiler_tier.forwarded_values(env) == ()


# A forwarded value with characters that URL and form encoding change.
_ODD = "tok/en+with:odd chars%@-4f9c2"


def _forward(monkeypatch: pytest.MonkeyPatch, value: str) -> dict[str, str]:
    """The worker forwards NPM_TOKEN holding `value`; a job environment that carries it."""
    monkeypatch.setenv("NPM_TOKEN", value)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    return {**compiler_tier.passthrough_env(repo_config()), "PATH": os.defpath}


def _encoded_copies(value: bytes) -> dict[str, bytes]:
    """The copies of `value` a build can print without printing it as it is."""
    copies = {
        "percent-encoded": quote(value, safe="").encode(),
        "form-encoded": quote_plus(value).encode(),
        "base64": base64.b64encode(value),
        "base64url": base64.urlsafe_b64encode(value),
    }
    # A Basic pair puts the value at each of the three offsets a base64 group has.
    for user in ("a", "ab", "abc"):
        copies[f"basic {user}:"] = base64.b64encode(user.encode() + b":" + value)
    return copies


@pytest.mark.parametrize("value", [_ODD, "p@s"], ids=["long", "three bytes"])
@pytest.mark.parametrize("form", sorted(_encoded_copies(b"-")))
async def test_an_encoded_copy_of_a_forwarded_value_is_masked(
    monkeypatch: pytest.MonkeyPatch, form: str, value: str
) -> None:
    env = _forward(monkeypatch, value)
    copy = _encoded_copies(value.encode())[form]
    done = await sandbox.run_job(
        ["printf", "auth=%s\\n", copy.decode()],
        env=env,
        timeout_s=30,
        merge_stderr=True,
        forwarded=compiler_tier.forwarded_values(env),
    )
    assert copy not in done.stdout
    assert done.stdout.startswith(b"auth=") and sandbox.FORWARDED_MASK in done.stdout


@pytest.mark.parametrize("before", range(6))
@pytest.mark.parametrize("after", range(3))
def test_a_base64_copy_is_masked_wherever_it_sits(before: int, after: int) -> None:
    """All of the copy but the characters that also carry a neighbouring byte."""
    value = _ODD.encode()
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        copy = encode(b"u" * before + value + b"v" * after)
        masked = output_mask.redact(copy, output_mask.spellings(_ODD), sandbox.FORWARDED_MASK)
        left = masked.replace(sandbox.FORWARDED_MASK, b"")
        assert len(copy) - len(left) >= 4 * (len(value) - 4) // 3


async def test_a_forwarded_value_that_is_not_utf8_is_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """os.environ holds such a value surrogate-escaped; the job prints its bytes."""
    env = _forward(monkeypatch, os.fsdecode(b"tok\xffen-not-utf8-4f9c2"))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    harness = _printing_tool(tmp_path / "harness", "run.sh")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    returncode, output, _ = await compiler_tier.run_harness(
        harness, checkout, [], env, out_dir=out_dir, timeout_s=60, readonly=[harness.parent]
    )
    assert returncode == 1
    assert output == "npm error 401 Unauthorized, token <forwarded-value>\n"


async def test_a_forwarded_value_is_masked_in_stdout_the_caller_parses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _forward(monkeypatch, _FORWARDED)
    done = await sandbox.run_job(
        ["printf", "%s\\n", _FORWARDED],
        env=env,
        timeout_s=30,
        keep_stdout=True,
        forwarded=compiler_tier.forwarded_values(env),
    )
    assert done.stdout == sandbox.FORWARDED_MASK + b"\n"


async def test_the_tail_cut_drops_a_forwarded_value_it_would_split(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the last _TAIL_BYTES of a stream are kept; a cut inside the value would
    leave its end unmasked at the head of the tail."""
    env = _forward(monkeypatch, _FORWARDED)
    monkeypatch.setattr(sandbox, "_TAIL_BYTES", 32)
    printed = "x" * 100 + _FORWARDED + "y" * 20
    done = await sandbox.run_job(
        ["printf", "%s\\n", printed],
        env=env,
        timeout_s=30,
        merge_stderr=True,
        forwarded=compiler_tier.forwarded_values(env),
    )
    assert done.stdout == b"y" * 20 + b"\n"


def test_a_one_letter_value_is_masked_in_one_pass() -> None:
    """Every copy is found in the output as printed, so the mask itself, which holds an
    `e`, is never masked again; copies that touch read as one mask."""
    mask = sandbox.FORWARDED_MASK
    masked = output_mask.redact(b"ZQ== e ee", output_mask.spellings("e"), mask)
    assert masked == mask + b" " + mask + b" " + mask


def test_copies_of_two_values_that_overlap_are_masked_whole() -> None:
    mask = sandbox.FORWARDED_MASK
    both = (*output_mask.spellings("abcd"), *output_mask.spellings("cdef"))
    assert output_mask.redact(b"[abcdef]", both, mask) == b"[" + mask + b"]"


def test_spans_are_the_runs_of_bytes_any_copy_covers() -> None:
    """Copies that overlap or touch, of one value or of several, are one span: checked
    against the bytes each copy covers, on short outputs of two letters, and on a run
    of overlapping copies of two values."""

    def covered(output: bytes, secrets: list[bytes]) -> list[tuple[int, int]]:
        hit = [False] * len(output)
        for secret in filter(None, secrets):
            for at in range(len(output) - len(secret) + 1):
                if output.startswith(secret, at):
                    hit[at : at + len(secret)] = [True] * len(secret)
        runs, at = [], 0
        for on, run in itertools.groupby(hit):
            n = len(list(run))
            if on:
                runs.append((at, at + n))
            at += n
        return runs

    rng = random.Random(0)
    for _ in range(5000):
        output = bytes(rng.choices(b"ab", k=rng.randint(0, 24)))
        secrets = [bytes(rng.choices(b"ab", k=rng.randint(0, 4))) for _ in range(rng.randint(0, 3))]
        assert output_mask.spans(output, secrets) == covered(output, secrets), (output, secrets)
    assert output_mask.spans(b"a" * 2**21, [b"aa", b"a"]) == [(0, 2**21)]


def test_a_value_of_one_or_two_bytes_is_masked_in_base64_only_whole() -> None:
    """Inside longer base64 text such a value decides at most two characters, which any
    base64 text holds: only its own whole encoding is a spelling."""
    assert set(output_mask.spellings("1")) == {b"1", b"MQ=="}
    assert set(output_mask.spellings("!?")) == {b"!?", b"%21%3F", b"IT8="}
    pair = base64.b64encode(b"user:!?")
    assert output_mask.redact(pair, output_mask.spellings("!?"), sandbox.FORWARDED_MASK) == pair


@pytest.mark.parametrize("before", range(3))
@pytest.mark.parametrize("after", range(3))
def test_a_three_byte_value_is_masked_in_base64_at_every_offset(before: int, after: int) -> None:
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        copy = encode(b"u" * before + b"!?#" + b"v" * after)
        masked = output_mask.redact(copy, output_mask.spellings("!?#"), sandbox.FORWARDED_MASK)
        assert sandbox.FORWARDED_MASK in masked


# --- classification reads the output as printed; what leaves the process is masked ---

# The Go harness's line for a module that would not build, and the values that spell
# part of its `skip <module>: ... failed` shape.
_MODULE_LINE = "./svc: go mod download failed: 401 Unauthorized"


class _DictRepo(_StateRepo):
    """The entry's state rows, for a whole tier pass."""

    def __init__(self, **state: str) -> None:
        super().__init__()
        self.state.update(state)


def _go_tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, script: str) -> Any:
    """A Go tier pass whose harness is `script`, with NPM_TOKEN holding `value` forwarded:
    the entry's state repository the pass records into."""
    from server.code.workers import scip_go_delta

    monkeypatch.setenv("NPM_TOKEN", value)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("go", "scip-go"):
        (tools / name).write_text("")
    harness = tools / "run_go_monorepo_delta.sh"
    harness.write_text(script)
    monkeypatch.setattr(scip_go_delta, "_HARNESS", harness)
    monkeypatch.setattr(scip_go_delta.settings, "code_scip_go_bin_dir", str(tools))
    monkeypatch.setattr(scip_go_delta.settings, "code_scip_go_path", "scip-go")
    monkeypatch.setattr(scip_go_delta.settings, "code_scip_go_modcache", str(tmp_path / "mod"))
    monkeypatch.setattr(
        scip_go_delta, "_resolve_paths", lambda cfg: (checkout, tmp_path / "bare", None)
    )
    monkeypatch.setattr(scip_go_delta, "git", AsyncMock(return_value=None))
    monkeypatch.setattr(scip_go_delta, "_module_dirs", AsyncMock(return_value=["svc"]))
    repo = _DictRepo(git_head="b" * 40)
    cfg = repo_config(org="o", namespace="ns", scip_producer="go")
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [cfg])
    return repo


def _masked(text: str, value: str) -> str:
    """`text` as the job's output shows it with `value` forwarded."""
    spelled = output_mask.spellings(value)
    return output_mask.redact(text.encode(), spelled, sandbox.FORWARDED_MASK).decode()


@pytest.mark.parametrize("value", ["go", "mod", "s", "i"])
async def test_a_forwarded_value_in_a_go_module_line_does_not_hide_its_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    value: str,
) -> None:
    """The harness exits 0 and names the module it skipped: the tier fails its record
    with kind `module`, and the module's line is masked (or withheld, for a value of
    one or two bytes) wherever the pass shows it."""
    from server.code.workers import scip_go_delta

    repo = _go_tier(tmp_path, monkeypatch, value, f"printf 'skip {_MODULE_LINE}\\n'\n")
    with caplog.at_level(logging.WARNING):
        result = await scip_go_delta.run_pass()
    record = tier_health.parse("go", repo.state.get(tier_health.state_key("go"), ""))
    assert record is not None and record.failing and record.kind == "module"
    shown = _shown(_MODULE_LINE, value)
    assert result.modules_skipped == [f"ns: {shown}"]
    assert record.error == f"TierDegraded: {shown}"
    assert _MODULE_LINE not in caplog.text


_GO_FAILURES = {
    "credential": "fatal: Authentication failed for 'https://example.com/org/repo/'",
    "timeout": "go: downloading example.com/x: timed out after 30s",
}


@pytest.mark.parametrize("value", ["t", "e"])
@pytest.mark.parametrize("kind", sorted(_GO_FAILURES))
async def test_a_forwarded_value_does_not_change_the_kind_of_a_harness_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: str,
    value: str,
) -> None:
    from server.code.workers import scip_go_delta

    line = _GO_FAILURES[kind]
    repo = _go_tier(tmp_path, monkeypatch, value, f'printf "%s\\n" "{line}"\nexit 1\n')
    with caplog.at_level(logging.WARNING):
        result = await scip_go_delta.run_pass()
    record = tier_health.parse("go", repo.state.get(tier_health.state_key("go"), ""))
    assert record is not None and record.failing and record.kind == kind
    shown = _shown(line, value)
    for seen in (record.error, caplog.text, "\n".join(result.errors)):
        assert shown in seen and line not in seen


@pytest.mark.parametrize("value", ["t", "e"])
async def test_a_forwarded_value_does_not_change_the_kind_of_an_install_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    value: str,
) -> None:
    monkeypatch.setenv("NPM_TOKEN", value)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    (checkout / "package.json").write_text('{"name":"smoke","version":"1.0.0"}')
    (checkout / "package-lock.json").write_text("{}")
    tools = tmp_path / "bin"
    tools.mkdir()
    line = "npm error Authentication failed for the registry"
    npm = tools / "npm"
    npm.write_text(f'#!/bin/sh\necho "{line}"\nexit 1\n')
    npm.chmod(0o755)
    env = {
        **compiler_tier.passthrough_env(repo_config()),
        "PATH": f"{tools}:{os.defpath}",
        "HOME": str(tmp_path),
    }
    repo: Any = _StateRepo()
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as failed:
        await typescript_dependencies.prepare_dependencies(checkout, (), env)
    await recorder.record(repo, "o", "ns", scip_ts_delta.PRODUCER, failed.value)
    record = tier_health.parse("x", repo.state[tier_health.state_key(scip_ts_delta.PRODUCER)])
    assert record is not None and record.kind == "credential"
    shown = _shown(line, value)
    for seen in (record.error, caplog.text, str(failed.value)):
        assert shown in seen and line not in seen


def _shown(text: str, value: str) -> str:
    """`text` as a job that carries `value` gives it out: masked, or withheld whole when
    `value` is too short to mask."""
    if len(value.encode()) < 3:
        return sandbox.FORWARDED_WITHHELD.decode()
    return _masked(text, value)


def _printed(text: bytes, value: str) -> Any:
    """`text` as a job with `value` forwarded printed it."""
    return output_mask.Unmasked.masking(text, output_mask.spellings(value), sandbox.FORWARDED_MASK)


def test_the_output_as_printed_gives_out_only_a_kind_or_masked_text() -> None:
    import copy
    import dataclasses
    import pickle

    line = f"skip {_MODULE_LINE}".encode()
    printed = _printed(line, "go")
    done = sandbox.JobResult(0, printed.masked(), b"", printed)
    for shown in (repr(printed), str(printed), f"{printed}", repr(done), str(done)):
        assert b"go mod" not in shown.encode()
    with pytest.raises(TypeError):
        bytes(printed)  # type: ignore[call-overload]
    for take in (copy.copy, copy.deepcopy, pickle.dumps, dataclasses.asdict):
        with pytest.raises(TypeError):
            take(done if take is dataclasses.asdict else printed)
    for route in (
        lambda: printed.__getstate__(),
        lambda: printed.__reduce__(),
        lambda: printed.__reduce_ex__(2),
        lambda: printed.__copy__(),
        lambda: printed.__deepcopy__({}),
        lambda: printed.__setstate__(None),
    ):
        with pytest.raises(TypeError):
            route()
    assert printed.kind("harness exit 1: ", chars=2000) == "module"
    assert printed.module_failures() == ([_masked(_MODULE_LINE, "go")], [])
    assert done.stdout == _masked(line.decode(), "go").encode()


def test_a_module_line_is_masked_whole_when_a_value_spans_its_line_break() -> None:
    """A value holding a line break masks across it: the module's line keeps no part."""
    printed = _printed(b"warm\nskip ./a: scip-go failed: x\nup\n", "x\nup")
    broken, unreachable = printed.module_failures()
    assert unreachable == [] and broken == ["./a: scip-go failed: <forwarded-value>"]


def test_a_module_whose_dependency_cannot_be_fetched_is_told_apart_as_printed() -> None:
    printed = _printed(
        b"skip ./a: go mod download failed: terminal prompts disabled\n"
        b"skip ./b: go mod download failed: 500\n",
        "terminal",
    )
    broken, unreachable = printed.module_failures()
    assert broken == ["./b: go mod download failed: 500"]
    assert unreachable == ["./a: go mod download failed: <forwarded-value> prompts disabled"]


async def test_the_output_is_masked_once_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`redact` is not idempotent when a value is in the mask (`val` in
    `<forwarded-value>`): `run_job` masks each stream once, in a worker thread, and the
    tiers' classification reads the spans that pass found rather than masking again."""
    import threading

    env = _forward(monkeypatch, "val")
    calls: list[str] = []
    spans = output_mask.spans

    def counted(output: bytes, secrets: Any) -> Any:
        calls.append(threading.current_thread().name)
        return spans(output, secrets)

    monkeypatch.setattr(output_mask, "spans", counted)
    done = await sandbox.run_job(
        ["printf", "skip ./val: go mod download failed: val\\n"],
        env=env,
        timeout_s=30,
        merge_stderr=True,
        forwarded=compiler_tier.forwarded_values(env),
    )
    printed = done.printed()
    assert printed.module_failures()[0] and printed.kind("", chars=2000) == "module"
    assert len(calls) == 2 and threading.main_thread().name not in calls
    assert done.stdout.count(sandbox.FORWARDED_MASK) == 2


async def test_a_large_output_does_not_stall_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A three-letter value, the shortest one masked rather than withheld, in a MiB of
    output: the mask and the tail cut run in a worker thread while the loop keeps
    serving."""
    import asyncio
    import time

    env = _forward(monkeypatch, "aaa")
    gaps: list[float] = []

    async def tick() -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.005)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    ticker = asyncio.create_task(tick())
    try:
        done = await sandbox.run_job(
            ["sh", "-c", "head -c 2097152 /dev/zero | tr '\\0' a"],
            env=env,
            timeout_s=60,
            merge_stderr=True,
            forwarded=compiler_tier.forwarded_values(env),
        )
        await asyncio.sleep(0.05)  # the tick after a stall records it
    finally:
        ticker.cancel()
    assert done.returncode == 0 and done.stdout == sandbox.FORWARDED_MASK
    assert max(gaps) < 0.25, max(gaps)
