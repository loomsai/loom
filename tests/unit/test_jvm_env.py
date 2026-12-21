"""jvm_env.sh wires only the sandbox relay's form (http://127.0.0.1:<port>) into the JVM
tools: Maven's settings.xml proxies, written into HOME only when JVM_OWN_HOME says HOME
is the pass's own, and the JVM proxy properties in MAVEN_OPTS after the harness's own
options and in SBT_OPTS, with sbt's heap, user.home and temporary directory. Any other
proxy (an operator's, with credentials or without a port) is not wired, and it says so on
stderr without echoing the value. Gradle gets the relay in GRADLE_OPTS, and the heap rule
of the gradle.properties it writes into GRADLE_USER_HOME (the harness's tests read the
whole file)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "jvm_env.sh"
_PRINT_ENV = "import json, os; print(json.dumps(dict(os.environ)))"
_RELAY = "-Dhttp.proxyHost=127.0.0.1 -Dhttp.proxyPort=3128 -Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort=3128"


def _run(home: Path, cwd: Path | None = None, **env: str) -> tuple[dict[str, str], str]:
    """The fake build's environment and the script's stderr, run in `cwd`."""
    done = subprocess.run(
        ["bash", str(_SCRIPT), sys.executable, "-c", _PRINT_ENV],
        cwd=cwd,
        env={"PATH": os.defpath, "HOME": str(home), **env},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout), done.stderr


def _proxies(home: Path) -> list[tuple[str, str, str, str]]:
    root = ET.parse(home / ".m2" / "settings.xml").getroot()
    return sorted(
        (
            p.findtext("protocol") or "",
            p.findtext("host") or "",
            p.findtext("port") or "",
            p.findtext("active") or "",
        )
        for p in root.iter("proxy")
    )


def test_relay_with_own_home(tmp_path: Path) -> None:
    home = tmp_path / "h"
    env, err = _run(home, HTTPS_PROXY="http://127.0.0.1:3128", JVM_OWN_HOME="1")
    assert _proxies(home) == [
        ("http", "127.0.0.1", "3128", "true"),
        ("https", "127.0.0.1", "3128", "true"),
    ]
    assert env["MAVEN_OPTS"] == f"{_RELAY} -Duser.home={home}"
    assert err == ""


def test_relay_trailing_slash(tmp_path: Path) -> None:
    home = tmp_path / "h"
    env, err = _run(home, HTTPS_PROXY="http://127.0.0.1:3128/", JVM_OWN_HOME="1")
    assert len(_proxies(home)) == 2
    assert env["MAVEN_OPTS"] == f"{_RELAY} -Duser.home={home}"
    assert err == ""


def test_relay_without_own_home(tmp_path: Path) -> None:
    home = tmp_path / "h"
    (home / ".m2").mkdir(parents=True)
    (home / ".m2" / "settings.xml").write_text("<settings>operator's</settings>\n")
    env, _err = _run(home, HTTPS_PROXY="http://127.0.0.1:3128")
    assert (home / ".m2" / "settings.xml").read_text() == "<settings>operator's</settings>\n"
    assert env["MAVEN_OPTS"] == f"{_RELAY} -Duser.home={home}"


def test_proxy_with_userinfo_not_wired(tmp_path: Path) -> None:
    home = tmp_path / "h"
    env, err = _run(home, HTTPS_PROXY="http://user:secret@proxy.example:8080", JVM_OWN_HOME="1")
    assert not (home / ".m2").exists()
    assert "proxyHost" not in env["MAVEN_OPTS"]
    assert "not the sandbox relay" in err
    assert "secret" not in err and "secret" not in env["MAVEN_OPTS"]


def test_proxy_without_port_not_wired(tmp_path: Path) -> None:
    home = tmp_path / "h"
    env, err = _run(home, HTTPS_PROXY="http://127.0.0.1", JVM_OWN_HOME="1")
    assert not (home / ".m2").exists()
    assert "proxyHost" not in env["MAVEN_OPTS"]
    assert "not the sandbox relay" in err


def test_no_proxy(tmp_path: Path) -> None:
    home = tmp_path / "h"
    env, err = _run(home, JVM_OWN_HOME="1")
    assert env["MAVEN_OPTS"] == f"-Duser.home={home}"
    assert not (home / ".m2").exists()
    assert err == ""


def test_keeps_harness_options(tmp_path: Path) -> None:
    harness = "-Xmx2048m -Djava.io.tmpdir=/t -Dmaven.compiler.maxmem=2048m"
    env, _err = _run(tmp_path / "h", MAVEN_OPTS=harness, HTTPS_PROXY="http://127.0.0.1:3128")
    assert env["MAVEN_OPTS"].startswith(harness + " ")
    assert env["MAVEN_OPTS"] == f"{harness} {_RELAY} -Duser.home={tmp_path / 'h'}"


def test_gradle_opts_carry_the_relay_and_the_jobs_paths(tmp_path: Path) -> None:
    """Gradle's client JVM gets the relay, user.home and the build's temporary directory
    after an inherited GRADLE_OPTS; without GRADLE_USER_HOME no gradle.properties is
    written anywhere."""
    home = tmp_path / "h"
    env, _err = _run(
        home, HTTPS_PROXY="http://127.0.0.1:3128", GRADLE_OPTS="-Dx=1", JVM_TMP=str(tmp_path / "t")
    )
    assert (
        env["GRADLE_OPTS"] == f"-Dx=1 {_RELAY} -Duser.home={home} -Djava.io.tmpdir={tmp_path / 't'}"
    )
    assert list(tmp_path.rglob("gradle.properties")) == []
    env, _err = _run(home, TMPDIR=str(tmp_path / "tmp"))
    assert env["GRADLE_OPTS"] == f"-Duser.home={home} -Djava.io.tmpdir={tmp_path / 'tmp'}"


def test_gradle_properties_keep_a_heap_that_names_xmx_alone(tmp_path: Path) -> None:
    """Only an -Xmx option is the repository's heap: -XX:MaxRAMPercentage is not, so
    the tier's heap is added after it."""
    home, gradle = tmp_path / "h", tmp_path / "g"
    for jvmargs, line in (
        ("-Xmx3g", "-Xmx3g"),
        ("-XX:MaxRAMPercentage=50 -Dfoo=-Xmx", "-XX:MaxRAMPercentage=50 -Dfoo=-Xmx -Xmx1024m"),
    ):
        _run(
            home,
            GRADLE_USER_HOME=str(gradle),
            JVM_GRADLE_JVMARGS=jvmargs,
            JVM_HEAP_MB="1024",
            JVM_TMP="/t",
        )
        props = (gradle / "gradle.properties").read_text().splitlines()
        assert props[2] == f"org.gradle.jvmargs={line} -Duser.home={home} -Djava.io.tmpdir=/t"


def test_sbt_opts(tmp_path: Path) -> None:
    """sbt's JVM reads neither MAVEN_OPTS nor TMPDIR: SBT_OPTS gives it the relay, the
    pass's home, the build's temporary directory and the tier's heap, after an inherited
    value; the -Xmx there also keeps the launcher's own default heap out."""
    home = tmp_path / "h"
    env, err = _run(
        home,
        HTTPS_PROXY="http://127.0.0.1:3128",
        JVM_TMP="/w/rw/jtmp",
        JVM_HEAP_MB="2048",
        SBT_OPTS="-Dinherited=1",
    )
    assert env["SBT_OPTS"] == (
        f"-Dinherited=1 {_RELAY} -Duser.home={home} -Djava.io.tmpdir=/w/rw/jtmp -Xmx2048m"
    )
    assert err == ""
    env, _err = _run(home, TMPDIR="/job/tmp")
    assert env["SBT_OPTS"] == f"-Duser.home={home} -Djava.io.tmpdir=/job/tmp -Xmx4096m"


@pytest.mark.parametrize(
    ("name", "text", "own"),
    [
        (".jvmopts", "-Xms512m\n-Xmx8g\n", True),
        (".sbtopts", "-batch\n-J-Xmx8g\n", True),
        (".jvmopts", "# -Xmx8g\n-Xss4m # -Xmx8g\n", False),
        (".sbtopts", "-mem 8192\n", False),
    ],
)
def test_sbt_keeps_the_root_s_own_heap(tmp_path: Path, name: str, text: str, own: bool) -> None:
    """sbt's launcher puts the root's .jvmopts, and the -J options of its .sbtopts, before
    SBT_OPTS, and the JVM keeps the last -Xmx: SBT_OPTS leaves the tier's heap out where
    either sets one. A heap in a comment, cut as the launcher cuts it, is none, and beside
    -mem SBT_OPTS keeps the tier's heap, which the launcher replaces with -mem's itself."""
    root = tmp_path / "root"
    root.mkdir()
    (root / name).write_text(text)
    env, _err = _run(tmp_path / "h", cwd=root, JVM_HEAP_MB="2048")
    assert ("-Xmx2048m" in env["SBT_OPTS"].split()) is not own
    assert any(o.startswith("-Djava.io.tmpdir=") for o in env["SBT_OPTS"].split())


def test_sbt_boot_socket_in_the_job_s_tmpdir(tmp_path: Path) -> None:
    """sbt makes its boot server socket's directory under XDG_RUNTIME_DIR, else under
    java.io.tmpdir, and stops when it cannot: an inherited XDG_RUNTIME_DIR, which can name
    a directory the job cannot write, is unset, so the socket goes in JVM_TMP."""
    env, _err = _run(tmp_path / "h", JVM_TMP="/w/rw/jtmp", XDG_RUNTIME_DIR="/run/user/1")
    assert "XDG_RUNTIME_DIR" not in env
    assert "-Djava.io.tmpdir=/w/rw/jtmp" in env["SBT_OPTS"].split()
