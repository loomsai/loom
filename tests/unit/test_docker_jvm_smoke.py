"""The JVM tier's docker smoke drives the worker's steps in order and fails on the first
broken one. The harness is faked (it writes the delta a real pass would), and so is the
checkout's move (git checkout and clean, without a repository job); the fixture, the
git repositories and the entry's directories are real. The Gradle fixture's wrapper is
faked in the run; `_gradle_wrapper` is checked on its own against a fake download."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

from scripts.gates import docker_jvm_smoke as smoke
from server.code.app.index.tier_health import ToolOutputError
from server.code.workers import scip_jvm_delta as w
from server.settings import settings
from tests.unit.clock_fake import ManualClock

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "scip_jvm"
_LINE = re.compile(
    r"jvm-smoke (\S+) (full|window) wall_s=\d+\.\d cpu_s=(-1|\d+\.\d) "
    r"cgroup_peak_mb=(-1|\d+) cache_mb=(\d+) documents=(\d+) roots=(\S*)"
)


class _Fakes:
    """The calls the smoke made, in order, and what the fakes do: the harness writes the
    delta and prints the built roots a real pass over the fixture would. Each harness
    call adds 2.5 s to the container's CPU time when `cgroup` holds a cpu.stat. The full
    pass downloads `cache_bytes` into the entry's m2/ and advances the gate's `clock` by
    `full_s`; the window advances it by `window_s`."""

    def __init__(self, cgroup: Path, clock: ManualClock) -> None:
        self.cgroup = cgroup
        self.clock = clock
        self.calls: list[tuple[str, ...]] = []
        self.raises: Exception | None = None
        self.full_paths = {name: dict(fx.full) for name, fx in smoke.FIXTURES.items()}
        self.retired = {name: list(fx.retired) for name, fx in smoke.FIXTURES.items()}
        self.roots = {name: fx.roots for name, fx in smoke.FIXTURES.items()}
        self.clean = True
        self.cache_bytes = 2 << 20
        self.full_s, self.window_s = 0.3, 0.0

    async def harness(
        self,
        checkout: Path,
        base: str,
        head: str,
        dirs: w.JvmDirs,
        tools: Any,
        *,
        cfg: Any,
        kept: Path | None = None,
    ) -> str:
        assert kept is None  # the smoke keeps every source
        self.calls.append(("harness", base, head))
        if self.raises is not None:
            raise self.raises
        name = checkout.parent.name  # the smoke's ROOT/<fixture>/src
        await asyncio.to_thread(self._write, name, checkout, base, head, dirs)
        self.clock.advance(self.full_s if base == "--full" else self.window_s)
        built = self.roots[name][0 if base == "--full" else 1]
        return "".join(f">> jvm build: {root} (maven)\n" for root in built.split(","))

    def _write(self, name: str, checkout: Path, base: str, head: str, dirs: w.JvmDirs) -> None:
        if (stat := self.cgroup / "cpu.stat").exists():
            used = int(stat.read_text().split()[1])
            stat.write_text(f"usage_usec {used + 2_500_000}\nuser_usec 0\n")
        fx = smoke.FIXTURES[name]
        retired: list[str] = []
        if base == "--full":
            names = {p: list(qs) for p, qs in self.full_paths[name].items()}
            retired = self.retired[name]
            if self.cache_bytes:
                (dirs.m2 / "dependency.jar").write_bytes(b"x" * self.cache_bytes)
        else:
            names = {fx.edit: [*fx.full[fx.edit], fx.extra]}
        files = [
            {"path": p, "symbols": [{"qualified_name": q} for q in qs]} for p, qs in names.items()
        ]
        delta = {"delta_version": 3, "commit": head, "files": files, "deleted_files": retired}
        (dirs.work / "delta.json").write_text(json.dumps(delta))
        # what a build leaves in the checkout, which the move must clean
        target = checkout / Path(fx.edit).parts[0] / "target"
        target.mkdir(exist_ok=True)
        (target / "Greeter.class").write_bytes(b"\xca\xfe")

    async def move_checkout(self, checkout: Path, target: str, *, timeout_s: float) -> None:
        self.calls.append(("move", target))
        await asyncio.to_thread(self._move, checkout, target)

    def _move(self, checkout: Path, target: str) -> None:
        subprocess.run(
            ["git", "-C", str(checkout), "checkout", "-q", "--force", target], check=True
        )
        if self.clean:
            subprocess.run(["git", "-C", str(checkout), "clean", "-ffdxq"], check=True)


def _fake_wrapper(upstream: Path, work: Path, version: str, java_home: Path) -> None:
    """What `gradle wrapper` leaves, without the download."""
    (upstream / "gradle" / "wrapper").mkdir(parents=True, exist_ok=True)
    (upstream / "gradlew").write_text("#!/bin/sh\n")
    (upstream / "gradle" / "wrapper" / "gradle-wrapper.properties").write_text(
        f"distributionUrl=gradle-{version}-bin.zip\n"
    )


@pytest.fixture
def fakes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Fakes:
    clock = ManualClock()
    monkeypatch.setattr(smoke.time, "monotonic", clock.monotonic)
    f = _Fakes(tmp_path / "cgroup", clock)
    monkeypatch.setattr(smoke, "ROOT", tmp_path / "jvm-smoke")
    monkeypatch.setattr(smoke, "sandbox_available", lambda: True)
    monkeypatch.setattr(smoke, "_CGROUP", f.cgroup)
    monkeypatch.setattr(settings, "code_sandbox_required", True)
    monkeypatch.setattr(settings, "code_scip_jvm_cache", "")  # restored after the smoke sets it
    tools = w._Tools(tmp_path / "scip-java", tmp_path / "jdk", "/usr/bin:/bin", [], ("mvn",))
    monkeypatch.setattr(w, "_tools", lambda: (tools, ""))
    monkeypatch.setattr(w, "_run_harness", f.harness)
    monkeypatch.setattr(smoke.tier_checkout, "move_checkout", f.move_checkout)
    monkeypatch.setattr(smoke, "_gradle_wrapper", _fake_wrapper)
    return f


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[str]]:
    rc = smoke.main(["--fixtures", str(FIXTURES), *args])
    return rc, capsys.readouterr().out.splitlines()


def _head(tmp_path: Path) -> str:
    upstream = tmp_path / "jvm-smoke" / "reactor" / "upstream"
    return subprocess.run(
        ["git", "-C", str(upstream), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()


def test_arguments() -> None:
    with pytest.raises(SystemExit) as no_fixtures:
        smoke._parse([])
    assert no_fixtures.value.code == 2
    with pytest.raises(SystemExit) as unknown:
        smoke._parse(["--fixtures", "f", "--only", "sbt"])
    assert unknown.value.code == 2
    args = smoke._parse(["--fixtures", "f", "--only", "reactor"])
    assert (args.fixtures, args.only) == (Path("f"), "reactor")


def test_a_line_per_pass_and_the_checkout_moved_between(
    fakes: _Fakes, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.cgroup.mkdir()
    (fakes.cgroup / "memory.peak").write_text(f"{300 << 20}\n")
    (fakes.cgroup / "cpu.stat").write_text("usage_usec 7000000\nuser_usec 0\n")
    rc, lines = _run(capsys, "--only", "reactor")
    assert rc == 0, lines
    head2 = _head(tmp_path)
    head1 = fakes.calls[0][2]
    assert fakes.calls == [("harness", "--full", head1), ("move", head2), ("harness", head1, head2)]
    full, checkout, window = lines
    assert re.fullmatch(r"jvm-smoke reactor checkout checkout_s=\d+\.\d", checkout)
    for line, stage, documents in ((full, "full", "2"), (window, "window", "1")):
        found = _LINE.fullmatch(line)
        assert found, line
        assert found.groups() == ("reactor", stage, "2.5", "300", "2", documents, "./")
    # the worker's cleanup ran after each pass: work/ is gone, the caches kept
    entry = tmp_path / "jvm-smoke" / "cache" / "smoke" / "jvm-reactor"
    assert entry.is_dir() and not (entry / "work").exists()
    assert (entry / "m2" / "dependency.jar").stat().st_size == fakes.cache_bytes


def test_a_full_pass_that_leaves_no_cache_fails_it(
    fakes: _Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.cache_bytes = 0
    rc, lines = _run(capsys, "--only", "reactor")
    assert (rc, lines[-1]) == (
        1,
        "FAIL reactor full: the full pass left no dependency cache in the entry (cache_mb=0)",
    )
    assert [c[0] for c in fakes.calls] == ["harness"]


@pytest.mark.parametrize("window_s", [2.0, 3.0], ids=["as-long", "longer"])
def test_a_window_no_faster_than_the_full_pass_fails_it(
    fakes: _Fakes, capsys: pytest.CaptureFixture[str], window_s: float
) -> None:
    """A window that took as long as the full pass did not build from the warm cache."""
    fakes.full_s, fakes.window_s = 2.0, window_s
    rc, lines = _run(capsys, "--only", "reactor")
    assert (rc, lines[-1]) == (
        1,
        f"FAIL reactor window: the window took {window_s:.1f} s, not less than the full "
        "pass's 2.0 s: it did not build from the kept cache",
    )


def test_without_cgroup_v2_cpu_and_peak_are_minus_1(
    fakes: _Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, lines = _run(capsys)
    assert rc == 0, lines
    assert " cpu_s=-1 cgroup_peak_mb=-1 " in lines[0]


def test_a_failed_harness_fails_the_full_pass(
    fakes: _Fakes, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.raises = ToolOutputError("jvm harness exited 1: mvn failed", kind="jvm_build")
    rc, lines = _run(capsys, "--only", "reactor")
    assert (rc, lines) == (1, ["FAIL reactor full: jvm harness exited 1: mvn failed"])
    assert [c[0] for c in fakes.calls] == ["harness"]
    assert not (tmp_path / "jvm-smoke" / "cache" / "smoke" / "jvm-reactor" / "work").exists()


def test_a_name_missing_from_the_full_delta_fails_it(
    fakes: _Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    del fakes.full_paths["reactor"]["scala-mod/src/main/scala/example/User.scala"]
    rc, lines = _run(capsys, "--only", "reactor")
    assert rc == 1
    assert lines[-1] == (
        "FAIL reactor full: scala-mod.src.main.scala.example.User::User.greet not in the "
        "delta at scala-mod/src/main/scala/example/User.scala"
    )
    assert [c[0] for c in fakes.calls] == ["harness"]


def test_the_four_roots_fixture_builds_each_root_and_the_window_one(
    fakes: _Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, lines = _run(capsys, "--only", "two-roots")
    assert rc == 0, lines
    full, _, window = lines
    for line, stage, roots in ((full, "full", "doc,lib,scl,svc"), (window, "window", "svc")):
        found = _LINE.fullmatch(line)
        assert found, line
        assert (found[1], found[2], found[7]) == ("two-roots", stage, roots)


@pytest.mark.parametrize("name", ["sbt2", "sbt3"])
def test_each_sbt_fixture_builds_its_root_once_a_pass(
    fakes: _Fakes, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    rc, lines = _run(capsys, "--only", name)
    assert rc == 0, lines
    full, _, window = lines
    for line, stage, documents in (
        (full, "full", str(len(smoke.FIXTURES[name].full))),
        (window, "window", "1"),
    ):
        found = _LINE.fullmatch(line)
        assert found, line
        assert (found[1], found[2], found[6], found[7]) == (name, stage, documents, "./")


@pytest.mark.parametrize(
    ("path", "text", "edited"),
    [
        (
            "Util.scala",
            "package example\n\ndef helper: Int = 1\n",
            'package example\n\ndef helper: Int = 1\ndef extra: String = "extra"\n',
        ),
        (
            "User.scala",
            "class User {\n  def greet = 1\n}\n",
            'class User {\n  def greet = 1\n  def extra: String = "extra"\n}\n',
        ),
        (
            "A.java",
            "class A {\n}\n",
            'class A {\n    public String extra() {\n        return "extra";\n    }\n}\n',
        ),
    ],
    ids=["scala3-top-level", "scala-class", "java"],
)
def test_the_window_s_edit_is_written_in_the_file_s_language(
    tmp_path: Path, path: str, text: str, edited: str
) -> None:
    """The method the window adds is the file's language: before a class's closing
    brace, or at the end of a Scala file of top-level definitions."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    (upstream / path).write_text(text)
    smoke._git(upstream, "init", "-q", "-b", "main")
    smoke._git(upstream, "add", "-A")
    smoke._git(upstream, "commit", "-q", "-m", "one")
    head = smoke._edit(upstream, path)
    assert (upstream / path).read_text() == edited
    assert smoke._git(upstream, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("stage", ["full", "window"])
def test_other_roots_built_fail_the_pass(
    fakes: _Fakes, capsys: pytest.CaptureFixture[str], stage: str
) -> None:
    full, window = fakes.roots["two-roots"]
    fakes.roots["two-roots"] = ("lib,svc", window) if stage == "full" else (full, "lib,svc")
    rc, lines = _run(capsys, "--only", "two-roots")
    want = "doc,lib,scl,svc" if stage == "full" else "svc"
    assert (rc, lines[-1]) == (1, f"FAIL two-roots {stage}: the pass built lib,svc, not {want}")


def test_a_path_missing_from_the_full_pass_s_deleted_files_fails_it(
    fakes: _Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.retired["two-roots"] = []
    rc, lines = _run(capsys, "--only", "two-roots")
    assert (rc, lines[-1]) == (
        1,
        "FAIL two-roots full: doc/examples/Example.java not in the delta's deleted_files",
    )


def test_a_checkout_left_unclean_fails_the_window(
    fakes: _Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.clean = False
    rc, lines = _run(capsys, "--only", "reactor")
    assert rc == 1
    assert lines[-2:] == [
        "FAIL reactor window: the checkout is not clean after move_checkout:",
        "?? java-mod/target/",
    ]
    assert [c[0] for c in fakes.calls] == ["harness", "move"]


@pytest.mark.parametrize(
    ("target", "name", "value", "reason"),
    [
        (smoke, "sandbox_available", lambda: False, "no repository-job sandbox in this container"),
        (settings, "code_sandbox_required", False, "LOOM_CODE_SANDBOX_REQUIRED is not true"),
    ],
    ids=["no-sandbox", "sandbox-not-required"],
)
def test_each_sandbox_guard_fails_before_any_fixture(
    fakes: _Fakes,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: object,
    name: str,
    value: object,
    reason: str,
) -> None:
    # the fixture passes both guards, so each case fails on its own guard alone
    monkeypatch.setattr(target, name, value)
    rc, lines = _run(capsys)
    assert (rc, lines) == (1, [f"FAIL sandbox: {reason}"])
    assert fakes.calls == []


def test_the_gradle_fixture_commits_its_wrapper_and_checks_every_name(
    fakes: _Fakes, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, lines = _run(capsys, "--only", "gradle")
    assert rc == 0, lines
    upstream = tmp_path / "jvm-smoke" / "gradle" / "upstream"
    tracked = subprocess.run(
        ["git", "-C", str(upstream), "ls-files"], capture_output=True, text=True, check=True
    ).stdout.split()
    assert {"gradlew", "gradle/wrapper/gradle-wrapper.properties"} <= set(tracked)
    assert {"settings.gradle.kts", "app/build.gradle.kts"} <= set(tracked)  # the templates

    item = "app/src/main/kotlin/com/acme/Item.kt"
    fakes.full_paths["gradle"][item] = fakes.full_paths["gradle"][item][:2]
    rc, lines = _run(capsys, "--only", "gradle")
    assert (rc, lines[-1]) == (
        1,
        f"FAIL gradle full: app.src.main.kotlin.com.acme.Item::Item::Item not in the delta "
        f"at {item}",
    )


# A stand-in for Gradle's launcher: `gradle wrapper` writes the three wrapper files, the
# properties recording the arguments and JAVA_HOME it ran with.
_LAUNCHER = """#!/bin/sh
mkdir -p gradle/wrapper
printf '#!/bin/sh\\n' > gradlew
printf 'jar' > gradle/wrapper/gradle-wrapper.jar
printf 'args=%s\\njava_home=%s\\n' "$*" "$JAVA_HOME" > gradle/wrapper/gradle-wrapper.properties
"""


def _distribution(version: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as dist:
        dist.writestr(f"gradle-{version}/bin/gradle", _LAUNCHER)
    return out.getvalue()


def _serve(monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]) -> list[str]:
    asked: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        asked.append(url)
        return io.BytesIO(files[url])

    monkeypatch.setattr(smoke.urllib.request, "urlopen", urlopen)
    return asked


def test_the_wrapper_comes_from_the_checked_distribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The distribution is checked against the published SHA-256, which `gradle wrapper`
    then pins in the properties; its script lands without the executable bit."""
    url = "https://services.gradle.org/distributions/gradle-8.14.3-bin.zip"
    dist = _distribution("8.14.3")
    sum_ = hashlib.sha256(dist).hexdigest()
    asked = _serve(monkeypatch, {url: dist, f"{url}.sha256": f"{sum_}\n".encode()})
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    smoke._gradle_wrapper(upstream, tmp_path / "work", "8.14.3", tmp_path / "jdk")
    assert asked == [url, f"{url}.sha256"]
    props = (upstream / "gradle" / "wrapper" / "gradle-wrapper.properties").read_text()
    assert props == (
        "args=--no-daemon --quiet wrapper --gradle-version 8.14.3 --distribution-type bin "
        f"--gradle-distribution-sha256-sum {sum_}\njava_home={tmp_path / 'jdk'}\n"
    )
    assert (upstream / "gradle" / "wrapper" / "gradle-wrapper.jar").read_bytes() == b"jar"
    assert not (upstream / "gradlew").stat().st_mode & 0o111
    assert not (upstream / "settings.gradle").exists()  # the empty project is the smoke's own


def test_a_distribution_that_fails_its_checksum_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://services.gradle.org/distributions/gradle-8.14.3-bin.zip"
    dist = _distribution("8.14.3")
    _serve(monkeypatch, {url: dist, f"{url}.sha256": b"0" * 64})
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    with pytest.raises(smoke.Failed) as failed:
        smoke._gradle_wrapper(upstream, tmp_path / "work", "8.14.3", tmp_path / "jdk")
    digest = hashlib.sha256(dist).hexdigest()
    assert str(failed.value) == f"{url} has SHA-256 {digest}, not the published {'0' * 64}"
    assert list(upstream.iterdir()) == []
    assert not (tmp_path / "work" / "gradle-8.14.3").exists()
