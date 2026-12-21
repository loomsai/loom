"""jvm_roots.py: the build roots of a JVM tree, read from a commit, decide what a pass
builds, which sources a window re-reads and retires, and the note line that says what no
build covers. Each case is a committed git repository; the functions read it through
`git cat-file --batch`, and the CLI runs as the harness runs it."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from server.code.workers import scip_jvm_delta

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "jvm_roots.py"

_SPEC = importlib.util.spec_from_file_location("jvm_roots_under_test", _SCRIPT)
assert _SPEC and _SPEC.loader
jvm_roots = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = jvm_roots
_SPEC.loader.exec_module(jvm_roots)

# A Gradle root without its wrapper: the skipped root these cases put beside the others.
_NO_WRAPPER = "no gradlew wrapper; Gradle is not installed for the tier"


def _git(work: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "core.quotePath=false", *args],
        check=True,
        capture_output=True,
        input=data,
    ).stdout


def _write(work: Path, files: dict[str, str | bytes]) -> None:
    for rel, text in files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text)


def _commit(work: Path, files: dict[str, str | bytes], gone: tuple[str, ...] = ()) -> str:
    """`files` written and `gone` removed in `work`, committed (the first call makes the
    repository); the commit."""
    if not work.exists():
        work.mkdir()
        _git(work, "init", "-q", "-b", "main")
    _write(work, files)
    for rel in gone:
        (work / rel).unlink()
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c")
    return _git(work, "rev-parse", "HEAD").decode().strip()


def _names_of(out: bytes) -> list[str]:
    return [name.decode() for name in out.split(b"\0") if name]


def _paths(work: Path, commit: str) -> list[str]:
    """The commit's paths, as the harness lists them."""
    return _names_of(_git(work, "ls-tree", "-r", "-z", "--name-only", commit))


def _nul(path: Path, names: list[str]) -> Path:
    path.write_bytes(b"".join(name.encode() + b"\0" for name in names))
    return path


def _names(path: Path) -> list[str]:
    return _names_of(path.read_bytes())


class _Tree:
    """A committed repository with its roots, as the functions read it."""

    def __init__(self, tmp_path: Path, files: dict[str, str | bytes]) -> None:
        self.tmp, self.work = tmp_path, tmp_path / "repo"
        self._at(_commit(self.work, files))

    def _at(self, head: str) -> None:
        self.head, self.paths = head, _paths(self.work, head)
        with jvm_roots.CommitReader(str(self.work), head) as reader:
            self.roots = jvm_roots.find_roots(self.paths, reader.read)
        self.by_dir = jvm_roots.by_dir(self.roots)

    def window(
        self, files: dict[str, str | bytes], gone: tuple[str, ...] = ()
    ) -> tuple[list[str], list[str]]:
        """`expand` over a commit that writes `files` and deletes `gone`; the tree moves
        to that commit."""
        base = self.head
        self._at(_commit(self.work, files, gone))
        changed, deleted = (
            _names_of(
                _git(
                    self.work,
                    "diff",
                    "--name-only",
                    "-z",
                    "--no-renames",
                    f"--diff-filter={f}",
                    base,
                    self.head,
                )
            )
            for f in "dD"
        )
        return jvm_roots.expand(self.by_dir, self.paths, changed, deleted)

    def cli(
        self, command: str, *args: str, kept: list[str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """The CLI command over the commit's paths (and `kept`, when given), as the
        harness runs it; `roots` writes `roots.bin`, which the other commands read."""
        common: list[str] = []
        if command != "touched":
            common += ["--paths", str(_nul(self.tmp / "tracked_all.txt", self.paths))]
        if kept is not None:
            common += ["--kept", str(_nul(self.tmp / "kept.txt", sorted(kept, key=str.encode)))]
        if command in ("roots", "langs"):
            common += ["--repo", str(self.work), "--commit", self.head]
        if command == "roots":
            common += ["--out", str(self.tmp / "roots.bin")]
        elif command in ("expand", "modules", "touched"):
            common += ["--roots", str(self.tmp / "roots.bin")]
        return subprocess.run(
            [sys.executable, str(_SCRIPT), command, *common, *args], capture_output=True, text=True
        )

    def lines(self, kept: list[str] | None = None) -> list[str]:
        done = self.cli("roots", kept=kept)
        assert done.returncode == 0, done.stderr
        return done.stdout.splitlines()

    def listed(self, command: str, kept: list[str] | None = None) -> list[str]:
        """What `sources` or `modules` writes, after `roots` wrote the roots."""
        self.lines(kept)
        out = self.tmp / f"{command}.txt"
        done = self.cli(command, "--out", str(out), kept=kept)
        assert done.returncode == 0, done.stderr
        return _names(out)

    def expanded(
        self, changed: list[str], deleted: list[str], kept: list[str] | None = None
    ) -> tuple[list[str], list[str]]:
        """What the CLI's `expand` rewrites the two lists to, after `roots`."""
        self.lines(kept)
        files = _nul(self.tmp / "changed.txt", changed), _nul(self.tmp / "deleted.txt", deleted)
        done = self.cli("expand", "--changed", str(files[0]), "--deleted", str(files[1]), kept=kept)
        assert done.returncode == 0, done.stderr
        return _names(files[0]), _names(files[1])

    def touched(self, names: list[str], kept: list[str] | None = None) -> list[str]:
        """What `touched` writes for the list `names`, after `roots`."""
        self.lines(kept)
        out = self.tmp / "built.bin"
        done = self.cli(
            "touched", "--list", str(_nul(self.tmp / "list.txt", names)), "--out", str(out)
        )
        assert done.returncode == 0, done.stderr
        return _names(out)

    def langs(self, root: str) -> str:
        """What `langs` prints for the maven root at `root`."""
        done = self.cli("langs", "--root", root)
        assert done.returncode == 0, done.stderr
        return done.stdout


def _pom(name: str) -> str:
    return f"<project><artifactId>{name}</artifactId></project>\n"


def _reactor(name: str, *modules: str, profile: tuple[str, ...] = ()) -> str:
    """A pom whose default reactor lists `modules`, and whose one profile adds `profile`."""
    listed = "".join(f"<module>{m}</module>" for m in modules)
    added = "".join(f"<module>{m}</module>" for m in profile)
    return (
        f"<project><artifactId>{name}</artifactId><modules>{listed}</modules>"
        f"<profiles><profile><id>p</id><modules>{added}</modules></profile></profiles>"
        "</project>\n"
    )


def test_top_most_root(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "pom.xml": _reactor("r", "a"),
            "a/pom.xml": _pom("a"),
            "a/src/main/java/A.java": "class A {}\n",
        },
    )
    assert tree.roots == [jvm_roots.Root("maven", ".", "")]
    assert tree.listed("modules") == [".", "a"]


def test_src_segment_is_never_a_root(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, {"pom.xml": _pom("r"), "src/test/resources/proj/pom.xml": _pom("p")})
    assert tree.roots == [jvm_roots.Root("maven", ".", "")]
    assert tree.listed("modules") == ["."]


def test_sibling_roots(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, {"svc/pom.xml": _pom("svc"), "lib/pom.xml": _pom("lib")})
    assert [(r.tool, r.dir) for r in tree.roots] == [("maven", "lib"), ("maven", "svc")]


@pytest.mark.parametrize(
    ("files", "root", "lines"),
    [
        (
            {"pom.xml": _pom("r"), "build.gradle": "plugins {}\n"},
            jvm_roots.Root("maven", ".", ""),
            [">> jvm root skipped: ./ (gradle: maven takes this directory)"],
        ),
        (
            {"build.gradle": "plugins {}\n", "build.sbt": "x\n"},
            jvm_roots.Root("gradle", ".", _NO_WRAPPER),
            [
                f">> jvm root skipped: ./ (gradle: {_NO_WRAPPER})",
                ">> jvm root skipped: ./ (sbt: gradle takes this directory)",
            ],
        ),
    ],
)
def test_tool_precedence(
    tmp_path: Path, files: dict[str, str | bytes], root: tuple[str, str, str], lines: list[str]
) -> None:
    """The first of TOOLS takes a directory, whether it builds or is skipped."""
    tree = _Tree(tmp_path, files)
    assert tree.roots == [root]
    assert tree.lines() == lines


def test_reactor_dirs(tmp_path: Path) -> None:
    """A root's default reactor: a module listed as a directory or as a pom file, a module
    of a module, and a Maven 4 subproject, in the POM namespace or none. A module only a
    profile adds, one outside the root, one with no tracked pom.xml and the modules of a
    pom that does not parse are left out."""
    r = (
        '<project xmlns="http://maven.apache.org/POM/4.0.0"><artifactId>r</artifactId>'
        "<modules><module> j </module><module>k/pom.xml</module><module>../out</module>"
        "<module>nopom</module><module>bad</module></modules>"
        "<profiles><profile><modules><module>p</module></modules></profile></profiles>"
        "</project>\n"
    )
    k = (
        '<project xmlns="http://maven.apache.org/POM/4.1.0"><artifactId>k</artifactId>'
        "<subprojects><subproject>m4</subproject></subprojects></project>\n"
    )
    tree = _Tree(
        tmp_path,
        {
            "r/pom.xml": r,
            "r/j/pom.xml": _reactor("j", "deep"),
            "r/j/deep/pom.xml": _pom("deep"),
            "r/k/pom.xml": k,
            "r/k/m4/pom.xml": _pom("m4"),
            "r/p/pom.xml": _pom("p"),
            "r/nopom/README.md": "no pom\n",
            "r/bad/pom.xml": "<project><modules><module>c</module></modules>",
            "r/bad/c/pom.xml": _pom("c"),
            "out/pom.xml": _pom("out"),
        },
    )
    root = jvm_roots.Root("maven", "r", "")
    poms = jvm_roots._pom_dirs(root, tree.paths)
    assert poms == {"r", "r/j", "r/j/deep", "r/k", "r/k/m4", "r/p", "r/bad", "r/bad/c"}
    with jvm_roots.CommitReader(str(tree.work), tree.head) as reader:
        reactor = jvm_roots.reactor_dirs(root, poms, reader.read)
    assert reactor == {"r", "r/j", "r/j/deep", "r/k", "r/k/m4", "r/bad"}


def test_langs_reads_only_the_root_s_own_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`langs` hands reactor_langs the root's own paths, as find_roots hands maven_skip,
    never every tracked path of the repository: a sibling root's, or one whose directory
    only starts with the root's name."""
    tree = _Tree(
        tmp_path,
        {
            "a/pom.xml": _pom("a"),
            "a/src/main/java/A.java": "class A {}\n",
            "ab/pom.xml": _pom("ab"),
            "ab/src/main/scala/B.scala": "object B\n",
        },
    )
    seen: list[list[str]] = []
    real = jvm_roots.reactor_langs

    def spy(root: object, paths: list[str], read: object) -> set[str]:
        seen.append(list(paths))
        return real(root, paths, read)

    monkeypatch.setattr(jvm_roots, "reactor_langs", spy)
    tracked = str(_nul(tmp_path / "tracked_all.txt", tree.paths))
    argv = ["langs", "--root", "a", "--paths", tracked, "--repo", str(tree.work)]
    assert jvm_roots.main([*argv, "--commit", tree.head]) == 0
    assert seen == [["a/pom.xml", "a/src/main/java/A.java"]]
    assert capsys.readouterr().out == "java\n"


def test_langs_default_reactor(tmp_path: Path) -> None:
    """`langs` names the languages of the sources outside resources whose deepest pom is
    in the root's default reactor, which picks scip-java (Java) or a plain Maven build
    (Scala alone): a module listed in `<modules>`, as a directory or a pom file, or in
    Maven 4's `<subprojects>` counts, and one only a profile adds or outside the root
    does not. A root pom that does not parse counts its own directory alone."""
    java, scala = "class J {}\n", "object S\n"
    m4 = (
        '<project xmlns="http://maven.apache.org/POM/4.1.0"><artifactId>{}</artifactId>'
        "<subprojects><subproject>next</subproject></subprojects></project>\n"
    )
    files: dict[str, str | bytes] = {
        # Java in `core`, Scala only in a profile's module
        "a/pom.xml": _reactor("a", "core", profile=("extra",)),
        "a/core/pom.xml": _pom("core"),
        "a/core/src/main/java/J.java": java,
        "a/extra/pom.xml": _pom("extra"),
        "a/extra/src/main/scala/S.scala": scala,
        # Java in a Maven 4 subproject
        "b/pom.xml": m4.format("b"),
        "b/next/pom.xml": _pom("next"),
        "b/next/src/main/java/J.java": java,
        # Java only in a profile's module and outside the root
        "c/pom.xml": _reactor("c", "../outside", profile=("extra",)),
        "c/extra/pom.xml": _pom("extra"),
        "c/extra/src/main/java/J.java": java,
        "outside/pom.xml": _pom("outside"),
        "outside/src/main/java/O.java": java,
        # Scala alone in `core`, listed by its pom file
        "d/pom.xml": _reactor("d", "core/pom.xml"),
        "d/core/pom.xml": _pom("core"),
        "d/core/src/main/scala/S.scala": scala,
        # both, Scala's suffix in capitals
        "e/pom.xml": _reactor("e", "core"),
        "e/core/pom.xml": _pom("core"),
        "e/core/src/main/java/J.java": java,
        "e/core/src/main/scala/S.SCALA": scala,
        # Scala in `core`, Java only as a test resource
        "f/pom.xml": _reactor("f", "core"),
        "f/core/pom.xml": _pom("core"),
        "f/core/src/main/scala/S.scala": scala,
        "f/core/src/test/resources/Fixture.java": java,
        # Scala in `core`, Java in a directory of `core` no source set holds
        "g/pom.xml": _reactor("g", "core"),
        "g/core/pom.xml": _pom("core"),
        "g/core/src/main/scala/S.scala": scala,
        "g/core/docs/Example.java": java,
        # a root pom that does not parse: its own directory's Java counts, `core`'s not
        "h/pom.xml": "<project><modules><module>core</module></modules>",
        "h/A.java": java,
        "h/core/pom.xml": _pom("core"),
        "h/core/src/main/scala/S.scala": scala,
    }
    tree = _Tree(tmp_path, files)
    assert {d: tree.langs(d) for d in "abcdefgh"} == {
        "a": "java\n",
        "b": "java\n",
        "c": "",
        "d": "scala\n",
        "e": "java scala\n",
        "f": "scala\n",
        "g": "java scala\n",
        "h": "java\n",
    }


def test_maven_root_with_neither_language_skipped(tmp_path: Path) -> None:
    """A Maven root whose default reactor holds no Java or Scala source outside resources
    while it owns one is skipped, since no build of it would write a document: Java only
    in a profile's module, or Kotlin and Java only as a resource. Its sources move to the
    deletions, and the note line names it, a root with Kotlin told that Kotlin is not
    indexed under Maven. A root with Scala alone builds."""
    skip = "no Java or Scala source in its default reactor"
    kotlin = f"{skip}; Kotlin under Maven is not indexed"
    tree = _Tree(
        tmp_path,
        {
            "e/pom.xml": _reactor("e", profile=("extra",)),
            "e/extra/pom.xml": _pom("extra"),
            "e/extra/src/main/java/E.java": "class E {}\n",
            "k/pom.xml": _pom("k"),
            "k/src/main/kotlin/K.kt": "class K\n",
            "k/src/main/resources/Gen.java": "class Gen {}\n",
            "s/pom.xml": _pom("s"),
            "s/src/main/scala/S.scala": "object S\n",
        },
    )
    assert tree.roots == [
        jvm_roots.Root("maven", "e", skip),
        jvm_roots.Root("maven", "k", kotlin),
        jvm_roots.Root("maven", "s", ""),
    ]
    assert tree.lines() == [
        f">> jvm root skipped: e (maven: {skip})",
        f">> jvm root skipped: k (maven: {kotlin})",
        f">> jvm: sources left out of the build: e (maven: {skip}); k (maven: {kotlin})",
    ]
    assert _names(tmp_path / "roots.bin") == [
        *("maven", "e", f"skip:{skip}"),
        *("maven", "k", f"skip:{kotlin}"),
        *("maven", "s", "build"),
    ]
    assert tree.langs("e") == ""
    assert tree.window({"e/extra/src/main/java/E.java": "class E { int n; }\n"}) == (
        [],
        ["e/extra/src/main/java/E.java"],
    )


def test_a_file_named_like_a_language_is_no_source_of_the_reactor(tmp_path: Path) -> None:
    """Files named `java` and `scala` at the top, with no suffix, are no sources, as
    `is_source` has it: a root whose only Java is a resource is skipped beside them."""
    tree = _Tree(
        tmp_path,
        {
            "pom.xml": _pom("r"),
            "java": "not a source\n",
            "SCALA": "not a source\n",
            "src/main/resources/Gen.java": "class Gen {}\n",
        },
    )
    assert tree.roots == [
        jvm_roots.Root("maven", ".", "no Java or Scala source in its default reactor")
    ]
    assert tree.langs(".") == ""


@pytest.mark.parametrize(
    ("path", "resource"),
    [
        ("a/src/test/resources/F.java", True),
        ("src/main/resources/x/G.kt", True),
        ("src/main/java/A.java", False),
        ("resources/A.java", False),
        ("a/src/resources/A.java", False),
        ("a/src/main/resources", False),
    ],
)
def test_is_resource(path: str, resource: bool) -> None:
    assert jvm_roots.is_resource(path) is resource


def test_touched(tmp_path: Path) -> None:
    """`touched` names each root that builds and owns a listed path, once and in byte
    order: never a skipped root, and nothing for a path under no root (`tools/Gen.java`)."""
    java = "class X {}\n"
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("svc"),
            "svc/src/main/java/S.java": java,
            "svc/src/main/java/T.java": java,
            "lib/pom.xml": _pom("lib"),
            "lib/src/main/java/L.java": java,
            "g/build.gradle": "plugins {}\n",
            "g/G.java": java,
            "doc/pom.xml": _pom("doc"),
            "doc/D.java": java,
        },
    )
    listed = [
        "svc/src/main/java/T.java",
        "g/G.java",
        "tools/Gen.java",
        "svc/src/main/java/S.java",
        "lib/src/main/java/L.java",
    ]
    assert tree.touched(listed) == ["maven", "lib", "maven", "svc"]
    assert jvm_roots.touched(tree.by_dir, listed) == [
        jvm_roots.Root("maven", "lib", ""),
        jvm_roots.Root("maven", "svc", ""),
    ]
    assert tree.touched([]) == []


def test_an_sbt_root_builds_only_for_its_scala(tmp_path: Path) -> None:
    """sbt's SemanticDB covers Scala alone and the meta-build is not converted: a window
    that changes only an sbt root's Java retires it without a build, and an sbt root
    whose only source is Java is skipped with its reason, which the note names, so a
    full run builds nothing there. A Maven root builds for its Java as before."""
    tree = _Tree(
        tmp_path,
        {
            **_sbt(None, "svc/"),
            "svc/src/main/java/J.java": "class J {}\n",
            "svc/project/Deps.scala": "object Deps\n",
            "lib/build.sbt": 'scalaVersion := "2.13.16"\n',
            "lib/src/main/java/L.java": "class L {}\n",
            "app/pom.xml": _pom("app"),
            "app/src/main/java/A.java": "class A {}\n",
        },
    )
    assert [(root.dir, root.skip) for root in tree.roots] == [
        ("app", ""),
        ("lib", _SBT_NO_SCALA),
        ("svc", ""),
    ]
    assert tree.lines() == [
        f">> jvm root skipped: lib (sbt: {_SBT_NO_SCALA})",
        f">> jvm: sources left out of the build: lib (sbt: {_SBT_NO_SCALA})",
    ]
    java = {"svc/src/main/java/J.java": "class J { }\n", "app/src/main/java/A.java": "class A{}\n"}
    changed, deleted = tree.window(java)
    assert (changed, deleted) == (["app/src/main/java/A.java"], ["svc/src/main/java/J.java"])
    assert tree.touched(changed) == ["maven", "app"]
    # a full run: every source, and the Java-only sbt root `lib` builds nothing
    assert tree.touched(tree.listed("sources")) == ["maven", "app", "sbt", "svc"]


@pytest.mark.parametrize(
    "files",
    [
        {"src/main/java/J.java": "class J {}\n"},
        {"project/Deps.scala": "object Deps\n", "src/main/java/J.java": "class J {}\n"},
        {"src/main/resources/Gen.scala": "object Gen\n"},
    ],
    ids=["java", "meta-build", "resource"],
)
def test_an_sbt_root_without_scala_outside_project_is_skipped(
    tmp_path: Path, files: dict[str, str | bytes]
) -> None:
    """An sbt root that owns a source but no Scala outside its project/ and resources (a
    Java project built with sbt, Scala only in the meta-build) is skipped with a reason,
    so the nothing-built note names it instead of the entry recording ok with no compiler
    row; its sources retire. One that owns no source at all builds nothing and is not
    skipped."""
    tree = _Tree(tmp_path, {"build.sbt": "\n", **files})
    assert tree.roots == [jvm_roots.Root("sbt", ".", _SBT_NO_SCALA)]
    assert tree.lines()[-1] == f"{jvm_roots.NOTHING_BUILT}./ (sbt: {_SBT_NO_SCALA})"
    assert tree.window({path: "// edited\n" for path in files}) == ([], sorted(files))
    (tmp_path / "empty").mkdir()
    assert _Tree(tmp_path / "empty", {"build.sbt": "\n"}).roots == [jvm_roots.Root("sbt", ".", "")]


def test_modules_only(tmp_path: Path) -> None:
    """`modules --only` lists the modules of the roots a pass built alone; a list that is
    not `touched`'s is a usage error."""
    java = "class X {}\n"
    tree = _Tree(
        tmp_path,
        {
            "a/pom.xml": _reactor("a", "sub"),
            "a/sub/pom.xml": _pom("sub"),
            "a/sub/src/main/java/S.java": java,
            "b/pom.xml": _pom("b"),
            "b/src/main/java/B.java": java,
        },
    )
    tree.lines()
    out = tmp_path / "modules.txt"
    built = _nul(tmp_path / "built.bin", ["maven", "a"])
    done = tree.cli("modules", "--out", str(out), "--only", str(built))
    assert done.returncode == 0, done.stderr
    assert _names(out) == ["a", "a/sub"]
    bad = _nul(tmp_path / "bad.bin", ["a"])
    done = tree.cli("modules", "--out", str(out), "--only", str(bad))
    assert done.returncode == 2
    assert "not a list of built roots" in done.stderr


def test_gradle_root_without_a_wrapper_skipped(tmp_path: Path) -> None:
    """A Gradle root without its wrapper is skipped; a pom below it is no module, and its
    source is still a source of a full run, which retires it since no build documents it."""
    tree = _Tree(
        tmp_path,
        {
            "settings.gradle.kts": 'rootProject.name = "x"\n',
            "app/src/main/java/A.java": "class A {}\n",
            "lib/pom.xml": _pom("lib"),
        },
    )
    assert tree.roots == [jvm_roots.Root("gradle", ".", _NO_WRAPPER)]
    assert tree.listed("sources") == ["app/src/main/java/A.java"]
    assert tree.listed("modules") == []


def _wrapper(d: str = ".", url: str | None = None) -> dict[str, str | bytes]:
    """The wrapper of a Gradle root at `d`: `gradlew` and its properties, whose
    distributionUrl is `url` (Gradle 8.14.3's, escaped as `gradle wrapper` writes it)."""
    top = "" if d == "." else d + "/"
    if url is None:
        url = r"https\://services.gradle.org/distributions/gradle-8.14.3-bin.zip"
    return {
        f"{top}gradlew": "#!/bin/sh\n",
        f"{top}gradle/wrapper/gradle-wrapper.properties": (
            f"distributionBase=GRADLE_USER_HOME\ndistributionUrl={url}\nzipStoreBase=GRADLE_USER_HOME\n"
        ),
    }


_KOTLIN_APP: dict[str, str | bytes] = {
    "settings.gradle.kts": 'rootProject.name = "g"\ninclude("app")\n',
    "app/build.gradle.kts": 'plugins { kotlin("jvm") version "2.1.21" }\n',
    "app/src/main/kotlin/com/acme/Item.kt": "package com.acme\nclass Item\n",
}
_GRADLE_SCALA_ONLY = "no Java or Kotlin source; Scala under Gradle is not indexed"
_NO_VERSION = "no readable Gradle version in gradle-wrapper.properties"
_DISTS = "https://services.gradle.org/distributions"


@pytest.mark.parametrize(
    ("url", "skip"),
    [
        (r"https\://services.gradle.org/distributions/gradle-8.5-all.zip", ""),
        ("https://services.gradle.org/distributions/gradle-9.0.0-rc-1-bin.zip", ""),
        ("https://services.gradle.org/distributions/gradle-8.14.3-bin.zip", ""),
        (
            "https://services.gradle.org/distributions/gradle-8.4-bin.zip",
            "Gradle 8.4 is older than 8.5, the first Gradle that runs on JDK 21",
        ),
        (
            "https://services.gradle.org/distributions/gradle-7.6.4-all.zip",
            "Gradle 7.6 is older than 8.5, the first Gradle that runs on JDK 21",
        ),
        ("https://mirror.example/dists/gradle.zip", _NO_VERSION),
        ("", _NO_VERSION),
        # a version part past six digits: `int()` refuses one past 4300, and a long one
        # would write a skip reason past the note's bound
        pytest.param(f"{_DISTS}/gradle-8.{'9' * 6}-bin.zip", "", id="6-digits"),
        pytest.param(f"{_DISTS}/gradle-8.{'9' * 4301}-bin.zip", _NO_VERSION, id="4301-digits"),
        pytest.param(f"{_DISTS}/gradle-7.{'9' * 7}-bin.zip", _NO_VERSION, id="7-digits"),
    ],
)
def test_gradle_wrapper_version(tmp_path: Path, url: str, skip: str) -> None:
    """A Gradle root builds through its wrapper at Gradle 8.5 or newer, read from the
    distributionUrl's file name; an older one, or a URL that names no distribution, is
    skipped."""
    tree = _Tree(tmp_path, {**_KOTLIN_APP, **_wrapper(url=url)})
    assert tree.roots == [jvm_roots.Root("gradle", ".", skip)]


def test_gradle_root_without_wrapper_properties(tmp_path: Path) -> None:
    files = {k: v for k, v in _wrapper().items() if k == "gradlew"}
    tree = _Tree(tmp_path, {**_KOTLIN_APP, **files})
    assert tree.roots == [jvm_roots.Root("gradle", ".", _NO_VERSION)]


def test_gradle_root_without_a_wrapper_is_the_nothing_built_line(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, _KOTLIN_APP)
    assert tree.lines() == [
        ">> jvm root skipped: ./ (gradle: no gradlew wrapper; Gradle is not installed for "
        "the tier)",
        ">> jvm: no build root builds this tree: ./ (gradle: no gradlew wrapper; Gradle is "
        "not installed for the tier)",
    ]


_ANDROID = "an Android build; the image has no Android SDK"


@pytest.mark.parametrize(
    ("files", "skip"),
    [
        ({"app/build.gradle.kts": 'plugins { id("com.android.application") }\n'}, _ANDROID),
        ({"app/build.gradle": "apply plugin: 'com.android.library'\n"}, _ANDROID),
        (
            {
                "gradle/libs.versions.toml": (
                    '[plugins]\nandroid-app = { id = "com.android.dynamic-feature", '
                    'version = "8.5.0" }\n'
                )
            },
            _ANDROID,
        ),
        # a build script under `src` is data, as a root file there is
        (
            {
                "app/src/test/resources/android-project/build.gradle": (
                    "apply plugin: 'com.android.application'\n"
                )
            },
            "",
        ),
    ],
)
def test_gradle_android_build_skipped(
    tmp_path: Path, files: dict[str, str | bytes], skip: str
) -> None:
    """A build script or the version catalog that names an Android Gradle plugin makes
    an Android build, which the image has no SDK for."""
    tree = _Tree(tmp_path, {**_KOTLIN_APP, **_wrapper(), **files})
    assert tree.roots == [jvm_roots.Root("gradle", ".", skip)]


def test_gradle_root_with_kotlin_builds(tmp_path: Path) -> None:
    """A `.kt` file is a source: a Gradle root with Kotlin alone builds, its sources are
    a full run's, and a change to one is re-read and touches the root."""
    tree = _Tree(tmp_path, {**_KOTLIN_APP, **_wrapper()})
    assert jvm_roots.is_source("a/B.KT") and jvm_roots.is_kotlin("a/B.Kt")
    assert tree.roots == [jvm_roots.Root("gradle", ".", "")]
    assert tree.lines() == []
    assert _names(tmp_path / "roots.bin") == ["gradle", ".", "build"]
    kt = "app/src/main/kotlin/com/acme/Item.kt"
    assert tree.listed("sources") == [kt]
    assert tree.touched([kt]) == ["gradle", "."]
    assert tree.window({kt: "package com.acme\nclass Item(val id: Long)\n"}) == ([kt], [])


@pytest.mark.parametrize("fixture", [False, True])
def test_gradle_scala_only_root_skipped(tmp_path: Path, fixture: bool) -> None:
    """A Gradle root with a wrapper whose only sources are Scala is skipped: scip-java
    does not index Scala under Gradle. A Java file under `src/test/resources/` is data,
    so it changes nothing, and both retire."""
    scala, java = "src/main/scala/S.scala", "src/test/resources/Fixture.java"
    files = {"build.gradle": "plugins { id 'scala' }\n", scala: "object S\n", **_wrapper()}
    if fixture:
        files[java] = "class Fixture {}\n"
    tree = _Tree(tmp_path, files)
    assert tree.roots == [jvm_roots.Root("gradle", ".", _GRADLE_SCALA_ONLY)]
    changed = {scala: "object S { val n = 1 }\n"} | (
        {java: "class Fixture { }\n"} if fixture else {}
    )
    assert tree.window(changed) == ([], sorted(changed))
    assert (
        tree.lines()[-1]
        == f">> jvm: no build root builds this tree: ./ (gradle: {_GRADLE_SCALA_ONLY})"
    )


def test_gradle_build_logic_is_not_a_source_for_the_scala_check(tmp_path: Path) -> None:
    """Kotlin under `buildSrc/` or a build the settings file includes is build logic,
    which scipCompileAll never indexes: a Scala root with it is still skipped. A Kotlin
    source of the build's own makes it build, and a change to build logic re-reads the
    root as a build file's change does, retiring the sources the build does not index."""
    files: dict[str, str | bytes] = {
        "build.gradle.kts": "plugins { scala }\n",
        "src/main/scala/S.scala": "object S\n",
        "buildSrc/src/main/kotlin/Conv.kt": "class Conv\n",
        **_wrapper(),
    }
    tree = _Tree(tmp_path, files)
    assert tree.roots == [jvm_roots.Root("gradle", ".", _GRADLE_SCALA_ONLY)]
    included = {
        "settings.gradle.kts": 'includeBuild("build-logic")\n',
        "build-logic/src/main/kotlin/Conventions.kt": "class Conventions\n",
    }
    (tmp_path / "included").mkdir()
    tree = _Tree(tmp_path / "included", files | included)
    assert tree.roots == [jvm_roots.Root("gradle", ".", _GRADLE_SCALA_ONLY, ("build-logic",))]
    (tmp_path / "builds").mkdir()
    tree = _Tree(tmp_path / "builds", files | included | {"app/src/main/kotlin/A.kt": "class A\n"})
    assert tree.roots == [jvm_roots.Root("gradle", ".", "", ("build-logic",))]
    assert tree.window({"buildSrc/src/main/kotlin/Conv.kt": "class Conv2\n"}) == (
        ["app/src/main/kotlin/A.kt"],
        [
            "build-logic/src/main/kotlin/Conventions.kt",
            "buildSrc/src/main/kotlin/Conv.kt",
            "src/main/scala/S.scala",
        ],
    )


def test_include_build(tmp_path: Path) -> None:
    """`includeBuild` with a literal directory, in Kotlin or Groovy and inside
    `pluginManagement`, names a build whose files are the root's build files; one outside
    the root and a computed argument are not read."""
    settings = (
        'pluginManagement {\n    includeBuild("build-logic")\n}\n'
        'includeBuild("./tools/conventions")\nincludeBuild("../outside")\n'
        'includeBuild(file("x"))\ninclude("app")\n'
    )
    files: dict[str, str | bytes] = {
        "settings.gradle.kts": settings,
        "app/src/main/java/A.java": "class A {}\n",
        "build-logic/settings.gradle.kts": "\n",
        "build-logic/src/main/kotlin/conventions.gradle.kts": "plugins { java }\n",
        "x/README.md": "x\n",
        **_wrapper(),
    }
    tree = _Tree(tmp_path, files)
    [root] = tree.roots
    assert root.included == ("build-logic", "tools/conventions")
    sources = ["app/src/main/java/A.java"]
    assert tree.window({"build-logic/src/main/kotlin/conventions.gradle.kts": "\n"}) == (
        sources,
        [],
    )
    assert tree.window({"tools/conventions/build.txt": "x\n"}) == (sources, [])
    assert tree.window({"x/README.md": "y\n"}) == ([], [])
    # through the CLI: roots.bin carries the included builds to `expand`
    assert tree.expanded(["tools/conventions/settings.gradle"], []) == (sources, [])
    groovy = {"settings.gradle": "includeBuild 'build-logic'\nincludeBuild('gen')\n"}
    (tmp_path / "groovy").mkdir()
    no_kts = {k: v for k, v in files.items() if k != "settings.gradle.kts"}
    assert _Tree(tmp_path / "groovy", no_kts | groovy).roots[0].included == ("build-logic", "gen")


@pytest.mark.parametrize(
    "changed",
    ["gradlew", "gradle.properties", "gradle/libs.versions.toml", "app/build.gradle", "buildSrc/x"],
)
def test_gradle_build_file_change_expands(tmp_path: Path, changed: str) -> None:
    tree = _Tree(tmp_path, {**_KOTLIN_APP, **_wrapper(), "README.md": "r\n"})
    assert tree.window({changed: "x\n"}) == (["app/src/main/kotlin/com/acme/Item.kt"], [])


def test_kotlin_under_maven(tmp_path: Path) -> None:
    """A Maven root with Kotlin alone is skipped with its reason; one that builds Java
    and holds Kotlin outside resources is counted in the left-out line, five roots named
    and the rest counted."""
    kotlin_only = _Tree(tmp_path, {"pom.xml": _pom("k"), "src/main/kotlin/K.kt": "class K\n"})
    assert kotlin_only.roots == [
        jvm_roots.Root(
            "maven",
            ".",
            "no Java or Scala source in its default reactor; Kotlin under Maven is not indexed",
        )
    ]
    mixed: dict[str, str | bytes] = {
        "pom.xml": _pom("m"),
        "src/main/java/J.java": "class J {}\n",
        "src/main/kotlin/A.kt": "class A\n",
        "src/main/kotlin/B.kt": "class B\n",
        "src/main/resources/Gen.kt": "class Gen\n",
    }
    for n, (files, entry) in enumerate(
        [
            (mixed, "2 Kotlin sources"),
            ({k: v for k, v in mixed.items() if k != "src/main/kotlin/B.kt"}, "1 Kotlin source"),
        ]
    ):
        (tmp_path / str(n)).mkdir()
        tree = _Tree(tmp_path / str(n), files)
        assert tree.roots == [jvm_roots.Root("maven", ".", "")]
        assert tree.lines() == [
            f">> jvm: sources left out of the build: {entry} under the Maven root ./; Kotlin "
            "under Maven is not indexed"
        ]
    seven: dict[str, str | bytes] = {}
    for n in range(1, 8):
        seven |= {
            f"m{n}/pom.xml": _pom(f"m{n}"),
            f"m{n}/J.java": "class J {}\n",
            f"m{n}/K.kt": "class K\n",
        }
    (tmp_path / "seven").mkdir()
    line = _Tree(tmp_path / "seven", seven).lines()[-1]
    assert line == jvm_roots.LEFT_OUT + "; ".join(
        [
            *(
                f"1 Kotlin source under the Maven root m{n}; Kotlin under Maven is not indexed"
                for n in range(1, 6)
            ),
            "and 2 more Maven roots with Kotlin",
        ]
    )
    assert scip_jvm_delta._note(line + "\n") == (
        "jvm_partly_built",
        line.removeprefix(jvm_roots.LEFT_OUT),
    )


_MAVEN_MIXED: dict[str, str | bytes] = {
    "pom.xml": _pom("m"),
    "src/main/java/J.java": "class J {}\n",
    "src/main/kotlin/A.kt": "class A\n",
    "src/main/resources/Gen.java": "class Gen {}\n",
}
_GRADLE_MIXED: dict[str, str | bytes] = {
    "build.gradle.kts": "plugins { java; scala }\n",
    "src/main/java/J.java": "class J {}\n",
    "src/main/scala/S.scala": "object S\n",
    "src/test/resources/F.kt": "class F\n",
    **_wrapper(),
}


@pytest.mark.parametrize(
    ("files", "path"),
    [
        (_MAVEN_MIXED, "src/main/kotlin/A.kt"),
        (_MAVEN_MIXED, "src/main/resources/Gen.java"),
        (_GRADLE_MIXED, "src/main/scala/S.scala"),
        (_GRADLE_MIXED, "src/test/resources/F.kt"),
    ],
    ids=["maven-kotlin", "maven-resource", "gradle-scala", "gradle-resource"],
)
def test_a_source_its_root_does_not_index_retires_without_a_build(
    tmp_path: Path, files: dict[str, str | bytes], path: str
) -> None:
    """A changed source the build of its root does not index (Kotlin under Maven, Scala
    under Gradle, resources) retires at once: a window that changes it alone builds no
    root, and one that changes Java beside it builds the root and still retires it."""
    tree = _Tree(tmp_path, files)
    assert [root.skip for root in tree.roots] == [""]
    changed, deleted = tree.window({path: "// edited\n"})
    assert (changed, deleted) == ([], [path])
    assert tree.touched(changed) == []
    assert tree.expanded([path], []) == ([], [path])
    java = "src/main/java/J.java"
    assert tree.window({path: "// again\n", java: "class J { }\n"}) == ([java], [path])
    assert tree.touched([java]) == [tree.roots[0].tool, "."]


def test_note_line_fits_the_record_with_every_kind(tmp_path: Path) -> None:
    """Every kind of entry with long names: the entries stay within 550 characters, the
    first root's entry whole and the no-root entry there; Kotlin entries go before roots,
    and the counts add up to what is not named, the Kotlin count without "more" when no
    Kotlin entry is named; no entry is cut in its middle."""
    from datetime import UTC, datetime

    from server.code.domain.index import tier_health

    def long(name: str) -> str:
        return name + "/" + "d" * (119 - len(name))

    old = "https://services.gradle.org/distributions/gradle-8.4-bin.zip"
    files: dict[str, str | bytes] = {}
    for n in range(1, 6):  # Kotlin-only Maven roots
        d = long(f"k{n}")
        files |= {f"{d}/pom.xml": _pom("k"), f"{d}/src/main/kotlin/K.kt": "class K\n"}
    for n in range(1, 3):  # Gradle older than 8.5
        d = long(f"o{n}")
        files |= {f"{d}/build.gradle": "\n", f"{d}/A.java": "class A {}\n", **_wrapper(d, old)}
    d = long("p")  # Android
    files |= {
        f"{d}/build.gradle.kts": 'plugins { id("com.android.application") }\n',
        f"{d}/A.kt": "class A\n",
        **_wrapper(d),
    }
    for n in range(1, 8):  # Maven roots that build, with Kotlin
        d = long(f"s{n}")
        files |= {
            f"{d}/pom.xml": _pom("s"),
            f"{d}/J.java": "class J {}\n",
            f"{d}/K.kt": "class K\n",
        }
    loose = "a" + "p" * 140 + "/Main.java"
    files[loose] = "class M {}\n"
    tree = _Tree(tmp_path, files)
    line = tree.lines()[-1]
    assert line.startswith(jvm_roots.LEFT_OUT)
    entries = line.removeprefix(jvm_roots.LEFT_OUT)
    assert len(entries) <= jvm_roots.NOTE_CHARS
    parts = re.split(r"; (?=…|and |\d+ (?:(?:Kotlin )?sources?|Maven roots?) )", entries)
    kotlin_reason = (
        "no Java or Scala source in its default reactor; Kotlin under Maven is not indexed"
    )
    assert parts[0] == f"…{long('k1')[-60:]} (maven: {kotlin_reason})"
    no_root = (
        "1 source in no build root (no pom.xml, Gradle or sbt build file above it; "
        f"first: …{loose[-60:]})"
    )
    assert no_root in parts
    named_roots = [p for p in parts if p.startswith("…")]
    named_kotlin = [p for p in parts if " Kotlin source" in p and "under the Maven root" in p]
    [more_roots] = [p for p in parts if p.startswith("and ") and p.endswith(" more roots")]
    assert named_kotlin == []  # dropped before any root
    assert parts[-1] == "7 Maven roots with Kotlin, which Maven does not index"
    assert len(named_roots) + int(more_roots.split()[1]) == 8
    assert all(p.endswith(")") or p.startswith("and ") for p in parts[:-1])
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert (
        tier_health.unavailable(None, "jvm", entries, now, kind="jvm_partly_built").error == entries
    )


def _jvmargs(tmp_path: Path, files: dict[str, str | bytes], d: str = ".") -> bytes:
    """What `gradle-jvmargs` prints for the root at `d` of a commit of `files`."""
    work = tmp_path / "repo"
    head = _commit(work, files)
    done = subprocess.run(
        [sys.executable, str(_SCRIPT), "gradle-jvmargs", "--repo", str(work), "--commit", head]
        + ["--dir", d],
        capture_output=True,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize(
    ("text", "value"),
    [
        (
            b"org.gradle.jvmargs=-Xmx2g \\\n  -Dfile.encoding=UTF-8\n",
            b"-Xmx2g -Dfile.encoding=UTF-8",
        ),
        (b"org.gradle.caching=true\n", b""),
        (b"# org.gradle.jvmargs=-Xmx1g\n! org.gradle.jvmargs=-Xmx1g\n", b""),
        (b"org.gradle.jvmargs : -Xmx1g\r\norg.gradle.jvmargs -Xmx3g\r\n", b"-Xmx3g"),
        (b"org.gradle.jvmargs=-Dp=a\\\\\nnext=1\n", b"-Dp=a\\\\"),
        (b"org.gradle\\.jvmargs=-Xmx1g\n", b""),
        (b"org.gradle.jvmargs=-Dname=caf\xe9 -Dq=\\u00e9\n", b"-Dname=caf\xe9 -Dq=\\u00e9"),
        (b"org.gradle.jvmargs=-Xmx1g \\", b"-Xmx1g "),
    ],
    ids=["continued", "absent", "comments", "last", "even", "escaped-key", "bytes", "eof"],
)
def test_gradle_jvmargs(tmp_path: Path, text: bytes, value: bytes) -> None:
    """`gradle-jvmargs` prints the value as the properties file writes it: continuation
    lines joined, escapes and bytes kept, the last of several; nothing without it."""
    assert _jvmargs(tmp_path, {"g/gradle.properties": text}, "g") == value


def test_gradle_jvmargs_reads_the_commit(tmp_path: Path) -> None:
    """The value comes from the commit, never the tree an earlier build may have
    changed: an edit in the tree, a file the commit lacks, a committed link and a file
    above READ_LIMIT give nothing of their own."""
    work = tmp_path / "repo"
    head = _commit(
        work,
        {
            "gradle.properties": "org.gradle.jvmargs=-Xmx1g\n",
            "big/gradle.properties": b"org.gradle.jvmargs=-Xmx1g\n" + b"#" * jvm_roots.READ_LIMIT,
            "real/gradle.properties": "org.gradle.jvmargs=-Xmx2g\n",
        },
    )
    (work / "link").mkdir()
    (work / "link/gradle.properties").symlink_to("../real/gradle.properties")
    head = _commit(work, {})
    (work / "gradle.properties").write_text("org.gradle.jvmargs=-Xmx9g\n")  # an edit in the tree
    for d, expected in ((".", b"-Xmx1g"), ("big", b""), ("link", b""), ("missing", b"")):
        done = subprocess.run(
            [sys.executable, str(_SCRIPT), "gradle-jvmargs", "--repo", str(work)]
            + ["--commit", head, "--dir", d],
            capture_output=True,
        )
        assert done.returncode == 0, done.stderr
        assert done.stdout == expected, d


_MISSING = "sbt is not installed for the tier; LOOM_CODE_SCIP_JVM_BIN_DIR"
_OLD_SBT = "sbt 1.8.3 is older than 1.9.0, the first sbt that runs on JDK 21"
_SBT_NO_SCALA = "no Scala source outside project/ and resources; Java under sbt is not indexed"


def _sbt(version: str | None, d: str = "") -> dict[str, str | bytes]:
    """An sbt root at `d` with one Scala source, pinning `version` in its
    project/build.properties (none without one)."""
    files: dict[str, str | bytes] = {
        f"{d}build.sbt": 'scalaVersion := "2.13.16"\n',
        f"{d}src/main/scala/A.scala": "object A\n",
    }
    if version is not None:
        files[f"{d}project/build.properties"] = f"sbt.version={version}\n"
    return files


@pytest.mark.parametrize(
    ("version", "skip"),
    [
        ("1.8.3", _OLD_SBT),
        # a pre-release comes before its release
        ("1.9.0-RC1", "sbt 1.9.0-RC1 is older than 1.9.0, the first sbt that runs on JDK 21"),
        ("1.9.0", ""),
        ("1.9.1-RC1", ""),
        ("1.13.2", ""),
        ("2.0.0-M3", "sbt 2 is not supported"),
        ("banana", "unreadable sbt.version 'banana'"),
        ("1.10.11 and a long tail", "unreadable sbt.version '1.10.11 and a long t'"),
        (None, ""),
    ],
)
def test_sbt_version_decides(tmp_path: Path, version: str | None, skip: str) -> None:
    """An sbt root builds on sbt 1.9.0 to 1.x, or on the tier's launcher when its
    build.properties pins none; another pin skips it, a pre-release of 1.9.0 among them,
    and an unreadable one is cut to its bound."""
    tree = _Tree(tmp_path, _sbt(version, "svc/"))
    assert tree.roots == [jvm_roots.Root("sbt", "svc", skip)]
    want = "build" if not skip else f"skip:{skip}"
    tree.lines()
    assert _names(tmp_path / "roots.bin") == ["sbt", "svc", want]


@pytest.mark.parametrize(
    ("text", "version"),
    [
        ("sbt.version=1.9.0\n", "1.9.0"),
        ("  sbt.version = 1.9.0  \r\n", "1.9.0"),
        ("sbt.version:1.8.3\n", "1.8.3"),
        ("# sbt.version=0.13.18\nsbt.version=1.9.0\n", "1.9.0"),
        ("sbt.version=1.8.0\nsbt.version=1.10.0\n", "1.10.0"),
        # a lone CR ends a line, as Java properties read it
        ("sbt.version=1.9.0\rother=1\r", "1.9.0"),
        ("other=1\rsbt.version=1.8.3\r", "1.8.3"),
        # a line ending in a backslash goes on in the next
        ("sbt.version=1.9.\\\n    0\n", "1.9.0"),
        ("sbt.versions=1.0.0\n", None),
        ("other=1\n", None),
    ],
)
def test_sbt_version_reads_as_properties(text: str, version: str | None) -> None:
    """The last `sbt.version` pin, its separator `=`, `:` or blank, a comment ignored, its
    lines ended and continued as Java properties end and continue them."""
    assert jvm_roots.sbt_version(text) == version


def test_missing_sbt_skips_every_sbt_root(tmp_path: Path) -> None:
    """`--missing sbt` skips each sbt root that would build, naming the operator's remedy;
    a root its own check skips keeps that reason, and a Maven root beside them builds."""
    tree = _Tree(
        tmp_path,
        {
            "app/pom.xml": _pom("app"),
            "app/src/main/java/A.java": "class A {}\n",
            **_sbt(None, "svc/"),
            **_sbt("1.8.3", "old/"),
        },
    )
    done = tree.cli("roots", "--missing", "sbt")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        f">> jvm root skipped: old (sbt: {_OLD_SBT})",
        f">> jvm root skipped: svc (sbt: {_MISSING})",
        f">> jvm: sources left out of the build: old (sbt: {_OLD_SBT}); svc (sbt: {_MISSING})",
    ]
    assert _names(tmp_path / "roots.bin") == [
        *("maven", "app", "build"),
        *("sbt", "old", f"skip:{_OLD_SBT}"),
        *("sbt", "svc", f"skip:{_MISSING}"),
    ]
    assert tree.lines() == [
        f">> jvm root skipped: old (sbt: {_OLD_SBT})",
        f">> jvm: sources left out of the build: old (sbt: {_OLD_SBT})",
    ]


@pytest.mark.parametrize(
    ("changed", "expands"),
    [
        ("svc/build.sbt", True),
        ("svc/core/build.sbt", True),
        ("svc/project/plugins.sbt", True),
        ("svc/project/build.properties", True),
        ("svc/project/Deps.scala", True),
        ("svc/README.md", False),
        ("svc/project/target/x.txt", False),
    ],
)
def test_an_sbt_build_file_change_re_reads_the_root(
    tmp_path: Path, changed: str, expands: bool
) -> None:
    """An `.sbt` file anywhere under the root, or a file right under its project/ (the
    meta-build), can change what sbt compiles: the root's sources are re-read."""
    tree = _Tree(tmp_path, {**_sbt(None, "svc/"), "app/pom.xml": _pom("app")})
    got = tree.window({changed: "x\n"})
    sources = ["svc/src/main/scala/A.scala"] if expands else []
    # meta-build code is a source its root's build does not index: it retires
    assert got == (sources, [changed] if changed.endswith(".scala") else [])


_A_ROOT = {
    "pom.xml": _pom("r"),
    "a/pom.xml": _pom("a"),
    "a/src/main/java/A.java": "class A {}\n",
    "b/src/main/scala/B.scala": "object B\n",
    "README.md": "r\n",
}


def test_build_file_change_expands(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, _A_ROOT)
    assert tree.window({"a/pom.xml": _pom("a2")}) == (
        ["a/src/main/java/A.java", "b/src/main/scala/B.scala"],
        [],
    )


@pytest.mark.parametrize("changed", [".mvn/maven.config", "a/.mvn/maven.config", "a/mvnw"])
def test_mvn_dir_change_expands(tmp_path: Path, changed: str) -> None:
    """A module builds in its own directory, where Maven finds that directory's `.mvn/`
    and scip-java its `mvnw`: each is a build file of the root, at any depth."""
    tree = _Tree(tmp_path, _A_ROOT)
    assert tree.window({changed: "-T2\n"}) == (
        ["a/src/main/java/A.java", "b/src/main/scala/B.scala"],
        [],
    )


_SIBLINGS: dict[str, str | bytes] = {
    "parent/pom.xml": _pom("parent"),
    "app/pom.xml": _pom("app"),
    "app/src/main/java/A.java": "class A {}\n",
    "lib/pom.xml": _pom("lib"),
    "lib/src/main/scala/L.scala": "object L\n",
    "g/build.gradle": "x\n",
    "g/src/main/java/G.java": "class G {}\n",
}


@pytest.mark.parametrize("deleted", [False, True])
def test_a_parent_pom_in_a_directory_of_its_own_re_reads_every_maven_root(
    tmp_path: Path, deleted: bool
) -> None:
    """`app` can name `parent/pom.xml` by `<relativePath>`, with no pom above both, so
    `parent` is a root that owns no source: a change to its pom re-reads every Maven root
    that builds, since only their poms tell which of them read it. The skipped Gradle
    root is not re-read."""
    tree = _Tree(tmp_path, _SIBLINGS)
    window = (
        tree.window({}, gone=("parent/pom.xml",))
        if deleted
        else tree.window({"parent/pom.xml": _pom("parent2")})
    )
    assert window == (["app/src/main/java/A.java", "lib/src/main/scala/L.scala"], [])


def test_a_mvn_dir_above_the_roots_re_reads_every_maven_root(tmp_path: Path) -> None:
    """The launcher finds `.mvn/` by walking up from the directory it builds in, so a
    `.mvn/` that no root holds reaches every Maven root."""
    tree = _Tree(tmp_path, {**_SIBLINGS, ".mvn/maven.config": "-T2\n"})
    assert tree.window({".mvn/maven.config": "-T4\n"}) == (
        ["app/src/main/java/A.java", "lib/src/main/scala/L.scala"],
        [],
    )


@pytest.mark.parametrize("pom", ["lib/pom.xml", "g/sub/pom.xml"])
def test_any_pom_re_reads_every_maven_root(tmp_path: Path, pom: str) -> None:
    """`app` can name a pom inside a root that owns sources by `<relativePath>` as it can
    one in a directory of its own, whether that root builds (`lib`) or is skipped (`g`):
    a change to any pom re-reads every Maven root that builds, and the skipped root's
    unchanged source is not re-read."""
    tree = _Tree(tmp_path, _SIBLINGS)
    assert tree.window({pom: _pom("lib2")}) == (
        ["app/src/main/java/A.java", "lib/src/main/scala/L.scala"],
        [],
    )


@pytest.mark.parametrize("changed", ["lib/.mvn/maven.config", "lib/mvnw"])
def test_a_root_s_wrapper_or_mvn_dir_re_reads_that_root_alone(tmp_path: Path, changed: str) -> None:
    """The launcher finds `.mvn/` by walking up from the directory it builds in, and
    scip-java runs that directory's `mvnw`: no build of another root reaches them."""
    tree = _Tree(tmp_path, _SIBLINGS)
    assert tree.window({changed: "-T2\n"}) == (["lib/src/main/scala/L.scala"], [])


def test_a_change_outside_the_build_files_expands_nothing(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, _A_ROOT)
    assert tree.window({"README.md": "r2\n", "a/notes.txt": "n\n"}) == ([], [])


def test_deleted_root_file_retires(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "old/pom.xml": _pom("old"),
            "old/src/main/java/O.java": "class O {}\n",
            "svc/pom.xml": _pom("s"),
        },
    )
    assert tree.window({}, gone=("old/pom.xml",)) == ([], ["old/src/main/java/O.java"])


def test_a_deleted_top_pom_rebuilds_the_roots_below_it(tmp_path: Path) -> None:
    """The root pom is gone and no root holds the top: `a` is a root of its own now,
    whose build no longer has the old root's pom as its parent, so its unchanged source
    is re-read; the source under no root retires."""
    tree = _Tree(tmp_path, _A_ROOT)
    assert tree.window({}, gone=("pom.xml",)) == (
        ["a/src/main/java/A.java"],
        ["b/src/main/scala/B.scala"],
    )


def test_a_pom_deleted_beside_a_gradle_file_retires_the_root(tmp_path: Path) -> None:
    """The Maven root is a Gradle root now, which is skipped: the sources Maven built
    retire, though no source and no Gradle file changed."""
    tree = _Tree(
        tmp_path,
        {
            "pom.xml": _pom("r"),
            "build.gradle": "x\n",
            "src/main/java/A.java": "class A {}\n",
        },
    )
    assert tree.window({}, gone=("pom.xml",)) == ([], ["src/main/java/A.java"])


def test_a_gradle_root_added_above_a_maven_root_retires_its_sources(tmp_path: Path) -> None:
    """`svc` is no root once a Gradle root holds the top, so its sources retire."""
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/S.java": "class S {}\n",
            "README.md": "r\n",
        },
    )
    assert tree.window({"settings.gradle": "x\n"}) == ([], ["svc/src/main/java/S.java"])


def test_a_gradle_file_beside_a_maven_root_re_reads_it(tmp_path: Path) -> None:
    """Maven still builds the directory: its sources are re-read, not retired."""
    tree = _Tree(tmp_path, {"pom.xml": _pom("r"), "src/main/java/A.java": "class A {}\n"})
    assert tree.window({"build.gradle": "x\n"}) == (["src/main/java/A.java"], [])


def test_source_under_skipped_root_retired(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "g/build.gradle": "x\n",
            "g/src/main/java/G.java": "class G {}\n",
        },
    )
    assert tree.window({"g/src/main/java/G.java": "class G { int n; }\n"}) == (
        [],
        ["g/src/main/java/G.java"],
    )


def test_case_insensitive_suffix(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, {"pom.xml": _pom("r"), "README.md": "r\n"})
    assert tree.window({"a/src/main/java/Upper.JAVA": "class Upper {}\n"}) == (
        ["a/src/main/java/Upper.JAVA"],
        [],
    )


def test_left_out_line(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/A.java": "class A {}\n",
            "tools/Gen.java": "class Gen {}\n",
        },
    )
    done = tree.cli("roots")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        ">> jvm: sources left out of the build: 1 source in no build root (no pom.xml, "
        "Gradle or sbt build file above it; first: tools/Gen.java)"
    ]


def test_left_out_line_names_a_skipped_root(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/A.java": "class A {}\n",
            "g/settings.gradle": "x\n",
            "g/src/main/java/G.java": "class G {}\n",
        },
    )
    assert tree.lines() == [
        f">> jvm root skipped: g (gradle: {_NO_WRAPPER})",
        f">> jvm: sources left out of the build: g (gradle: {_NO_WRAPPER})",
    ]


def test_newline_in_name(tmp_path: Path) -> None:
    """A name holding a newline is carried whole through the CLI's lists."""
    tree = _Tree(tmp_path, {"pom.xml": _pom("r"), "README.md": "r\n"})
    weird = "a/src/main/java/we\nird.java"
    assert tree.window({weird: "class W {}\n"}) == ([weird], [])
    assert tree.expanded([weird], []) == ([weird], [])


def test_a_name_never_breaks_its_line(tmp_path: Path) -> None:
    """A root directory or a source under no root whose name holds a line break prints
    escaped: a crafted name forges no note line, and the worker reads none."""
    forged = f"{jvm_roots.NOTHING_BUILT}y"
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/A.java": "class A {}\n",
            f"g\r{forged}/build.gradle": "x\n",
            f"g\r{forged}/src/main/java/G.java": "class G {}\n",
            f"!/x\n{forged}.java": "class X {}\n",
        },
    )
    root = f"g\\r{forged} (gradle: {_NO_WRAPPER})"
    done = tree.cli("roots")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        f">> jvm root skipped: {root}",
        f">> jvm: sources left out of the build: {root}; 1 source in no build root (no "
        f"pom.xml, Gradle or sbt build file above it; first: !/x\\n{forged}.java)",
    ]
    assert scip_jvm_delta._note(done.stdout) == (
        "jvm_partly_built",
        done.stdout.splitlines()[-1].removeprefix(jvm_roots.LEFT_OUT),
    )


def test_shown_prints_a_directory_as_the_roots_lines_do(tmp_path: Path) -> None:
    """The harness prints a module's directory through `shown`: one line a directory,
    in the list's order, escaped as the roots step escapes a name."""
    forged = f"x\n{jvm_roots.NOTHING_BUILT}y"
    listed = tmp_path / "modules.txt"
    listed.write_bytes(b"".join(d + b"\0" for d in (b".", forged.encode(), b"\x80", b"a/b")))
    done = subprocess.run(
        [sys.executable, str(_SCRIPT), "shown", "--list", str(listed)],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["./", f"x\\n{jvm_roots.NOTHING_BUILT}y", "\\udc80", "a/b"]


def test_reads_the_commit_not_the_worktree(tmp_path: Path) -> None:
    """The reader gives the committed file, not the worktree's edit, and roots come from
    the commit's paths, not an untracked root file."""
    tree = _Tree(tmp_path, {"pom.xml": _pom("committed")})
    (tree.work / "pom.xml").write_text(_pom("edited"))
    (tree.work / "build.sbt").write_text("x\n")
    with jvm_roots.CommitReader(str(tree.work), tree.head) as reader:
        assert reader.read("pom.xml") == _pom("committed")
    assert tree.lines() == []
    assert _names(tmp_path / "roots.bin") == ["maven", ".", "build"]


def test_nothing_built_line(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path, {"settings.gradle.kts": "x\n", "app/src/main/java/A.java": "class A {}\n"}
    )
    assert tree.lines() == [
        f">> jvm root skipped: ./ (gradle: {_NO_WRAPPER})",
        f">> jvm: no build root builds this tree: ./ (gradle: {_NO_WRAPPER})",
    ]


def test_nothing_built_line_names_five(tmp_path: Path) -> None:
    files: dict[str, str | bytes] = {f"g{n}/build.gradle": "x\n" for n in range(1, 8)}
    files |= {f"g{n}/src/main/java/A{n}.java": "class A {}\n" for n in range(1, 8)}
    files |= {"tools/Main.java": "class M {}\n", "tools/Gen.java": "class G {}\n"}
    lines = _Tree(tmp_path, files).lines()
    assert lines[:7] == [f">> jvm root skipped: g{n} (gradle: {_NO_WRAPPER})" for n in range(1, 8)]
    assert lines[7:] == [
        ">> jvm: no build root builds this tree: "
        + "; ".join(f"g{n} (gradle: {_NO_WRAPPER})" for n in range(1, 6))
        + "; and 2 more roots; 2 sources in no build root (no pom.xml, Gradle or sbt build "
        "file above them; first: tools/Gen.java)"
    ]


def test_nothing_built_line_without_a_root(tmp_path: Path) -> None:
    """A tree whose last pom was deleted, or a Mill build: no root at all."""
    tree = _Tree(tmp_path, {"mod/src/main/java/A.java": "class A {}\n", "README.md": "r\n"})
    assert tree.roots == []
    done = tree.cli("roots")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        ">> jvm: no build root builds this tree: 1 source in no build root (no pom.xml, "
        "Gradle or sbt build file above it; first: mod/src/main/java/A.java)"
    ]
    assert tree.listed("sources") == ["mod/src/main/java/A.java"]
    assert tree.window({"mod/src/main/java/A.java": "class A { int n; }\n"}) == (
        [],
        ["mod/src/main/java/A.java"],
    )


def test_no_nothing_built_line_when_a_root_builds(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/A.java": "class A {}\n",
            "g/build.gradle": "x\n",
            "g/src/main/java/G.java": "class G {}\n",
        },
    )
    lines = tree.lines()
    assert not any(line.startswith(jvm_roots.NOTHING_BUILT) for line in lines)
    assert lines[-1] == f">> jvm: sources left out of the build: g (gradle: {_NO_WRAPPER})"


def test_no_note_line_without_a_source(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, {"g/settings.gradle": "x\n", "README.md": "r\n"})
    assert tree.lines() == [f">> jvm root skipped: g (gradle: {_NO_WRAPPER})"]


def test_no_left_out_line_when_every_source_builds(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/A.java": "class A {}\n",
            "g/build.gradle": "x\n",
        },
    )
    assert tree.lines() == [f">> jvm root skipped: g (gradle: {_NO_WRAPPER})"]


def test_note_lines_are_the_ones_the_worker_reads() -> None:
    assert jvm_roots.NOTHING_BUILT == scip_jvm_delta.NOTHING_BUILT
    assert jvm_roots.LEFT_OUT == scip_jvm_delta.LEFT_OUT


def test_reader_starts_one_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """300 poms read through one reader start one `git cat-file --batch` process."""
    files: dict[str, str | bytes] = {"pom.xml": _pom("r")}
    files |= {f"m{n}/pom.xml": _pom(f"m{n}") for n in range(300)}
    tree = _Tree(tmp_path, files)
    wrap, log = tmp_path / "git-bin", tmp_path / "git.log"
    wrap.mkdir()
    real = shutil.which("git")
    assert real
    (wrap / "git").write_text(f'#!/usr/bin/env bash\necho "$*" >>"{log}"\nexec "{real}" "$@"\n')
    (wrap / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{wrap}{os.pathsep}{os.environ['PATH']}")
    with jvm_roots.CommitReader(str(tree.work), tree.head) as reader:
        texts = [reader.read(f"m{n}/pom.xml") for n in range(300)]
    assert texts == [_pom(f"m{n}") for n in range(300)]
    assert [line for line in log.read_text().splitlines() if "cat-file" in line] == [
        f"-C {tree.work} cat-file --batch"
    ]


def test_reader_missing_and_large(tmp_path: Path) -> None:
    """A missing path and a blob above 1 MiB read as None, and the stream stays in step:
    the next read gives the small file."""
    big = b"<project>" + b" " * (2 << 20) + b"</project>\n"
    tree = _Tree(tmp_path, {"pom.xml": big, "small/pom.xml": _pom("small")})
    with jvm_roots.CommitReader(str(tree.work), tree.head) as reader:
        got = [reader.read(p) for p in ("missing/pom.xml", "pom.xml", "small/pom.xml")]
    assert got == [None, None, _pom("small")]


@pytest.mark.parametrize("bad", ["no paths", "unreadable paths"])
def test_usage_error(tmp_path: Path, bad: str) -> None:
    args = ["--repo", str(tmp_path), "--commit", "HEAD", "--out", str(tmp_path / "roots.bin")]
    if bad == "unreadable paths":
        args += ["--paths", str(tmp_path / "none")]
    done = subprocess.run(
        [sys.executable, str(_SCRIPT), "roots", *args], capture_output=True, text=True
    )
    assert done.returncode == 2
    if bad == "unreadable paths":
        assert done.stderr.startswith(f"jvm_roots: cannot read {tmp_path / 'none'}")


_KEPT_TREE: dict[str, str | bytes] = {
    "app/pom.xml": _pom("app"),
    "app/src/main/java/A.java": "class A {}\n",
    "tools/pom.xml": _pom("tools"),
    "tools/sub/pom.xml": _pom("sub"),
    "tools/src/main/java/T.java": "class T {}\n",
    "vendor/lib/V.java": "class V {}\n",
}


def test_kept_sources_only(tmp_path: Path) -> None:
    """A source the entry refuses is no source: `tools` owns none, so no line names it
    and no pass builds it, and the source under no root is in no note; a window that
    changes the refused source re-reads nothing. Roots come from every tracked path, the refused ones too."""
    tree = _Tree(tmp_path, _KEPT_TREE)
    kept = [p for p in tree.paths if p not in ("tools/src/main/java/T.java", "vendor/lib/V.java")]
    roots = ["maven", "app", "build", "maven", "tools", "build"]  # tools/sub is no root
    assert tree.lines(kept) == []
    assert _names(tmp_path / "roots.bin") == roots
    assert tree.listed("sources", kept) == ["app/src/main/java/A.java"]
    assert tree.expanded(["tools/src/main/java/T.java"], [], kept) == ([], [])
    assert tree.touched(tree.listed("sources", kept), kept) == ["maven", "app"]
    tree.lines([p for p in kept if p != "tools/pom.xml"])  # a refused pom is still a root
    assert _names(tmp_path / "roots.bin") == roots
    assert tree.lines() == [
        ">> jvm: sources left out of the build: 1 source in no build root (no pom.xml, "
        "Gradle or sbt build file above it; first: vendor/lib/V.java)"
    ]


def test_kept_leaves_deletions_alone(tmp_path: Path) -> None:
    """The list holds paths at the head, which a deleted path never is: a deletion of
    a source the list cannot name passes through."""
    tree = _Tree(tmp_path, _KEPT_TREE)
    assert tree.window({}, gone=("tools/src/main/java/T.java",)) == (
        [],
        ["tools/src/main/java/T.java"],
    )
    kept = [p for p in tree.paths if p != "vendor/lib/V.java"]
    assert tree.expanded([], ["tools/src/main/java/T.java"], kept) == (
        [],
        ["tools/src/main/java/T.java"],
    )


def test_lists_are_in_byte_order(tmp_path: Path) -> None:
    """`sources` writes byte order whatever order it reads: `\\x80/A.java`, a name that
    is not UTF-8, sorts before `é/E.java` by its bytes and after it as text."""
    names = [b"\x80/A.java", "é/E.java".encode(), b"a/B.java", b"a/a.java", b"a-b/C.java"]
    paths = tmp_path / "paths.txt"
    paths.write_bytes(b"".join(name + b"\0" for name in sorted(names, reverse=True)))
    out = tmp_path / "sources.txt"
    done = subprocess.run(
        [sys.executable, str(_SCRIPT), "sources", "--paths", str(paths), "--out", str(out)],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    c_locale = {**os.environ, "LC_ALL": "C"}
    sorted_by_c = subprocess.run(
        ["sort", "-z"], input=paths.read_bytes(), capture_output=True, check=True, env=c_locale
    ).stdout
    assert out.read_bytes() == sorted_by_c
    kept = tmp_path / "sorted-kept.txt"
    kept.write_bytes(sorted_by_c)
    common = subprocess.run(
        ["comm", "-z", "-12", str(out), str(kept)], capture_output=True, check=True, env=c_locale
    ).stdout
    assert common == sorted_by_c


# --- a failed root's fixed line (`failure`) -------------------------------------------

_TREE_DIR = "/work/tree"
_TRAILER = (
    "[ERROR]\n"
    "[ERROR] To see the full stack trace of the errors, re-run Maven with the -e switch.\n"
    "[ERROR] Re-run Maven using the -X switch to enable full debug logging.\n"
    "[ERROR]\n"
    "[ERROR] For more information about the errors and possible solutions, please read the "
    "following articles:\n"
    "[ERROR] [Help 1] http://cwiki.apache.org/confluence/display/MAVEN/MojoFailureException\n"
    "[ERROR]\n"
    "[ERROR] After correcting the problems, you can resume the build with the command\n"
    "[ERROR]   mvn <args> -rf :app\n"
)
_COMPILER_PLUGIN = (
    "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin:3.13.0:"
    "compile (default-compile) on project app: Compilation failure\n"
)
MAVEN_COMPILE = (
    "[INFO] BUILD FAILURE\n"
    "[INFO] ------------------------------------------------------------------------\n"
    + _COMPILER_PLUGIN
    + "[ERROR] /work/tree/app/src/main/java/com/acme/App.java:[12,9] cannot find symbol\n"
    "[ERROR]   symbol:   class Foo\n"
    "[ERROR]   location: class com.acme.App\n"
    "[ERROR] -> [Help 1]\n" + _TRAILER
)
MAVEN_COMPILE_LINE = (
    ">> jvm build failed: ./: [ERROR] app/src/main/java/com/acme/App.java:[12,9] cannot find symbol"
)
_DEPENDENCY_ERROR = (
    "[ERROR] Failed to execute goal on project app: Could not resolve dependencies for project "
    "com.acme:app:jar:1.0: Could not transfer artifact org.example:lib:jar:2.0 from/to central "
    "(https://repo.maven.apache.org/maven2): Connection refused"
)
MAVEN_DEPENDENCY = f"{_DEPENDENCY_ERROR} -> [Help 1]\n{_TRAILER}"
_GRADLE_TRY = (
    "\n* Try:\n> Run with --stacktrace option to get the stack trace.\n"
    "> Run with --info or --debug option to get more log output.\n"
    "> Get more help at https://help.gradle.org.\n\nBUILD FAILED in 21s\n"
)
GRADLE_KOTLIN = (
    "> Task :app:compileKotlin FAILED\n"
    "e: file:///work/tree/app/src/main/kotlin/com/acme/Item.kt:7:16 Unresolved reference "
    "'pricee'.\n\nFAILURE: Build failed with an exception.\n\n* What went wrong:\n"
    "Execution failed for task ':app:compileKotlin'.\n"
    "> A failure occurred while executing org.jetbrains.kotlin.compilerRunner."
    "GradleCompilerRunnerWithWorkers$GradleKotlinCompilerWorkAction\n" + _GRADLE_TRY
)
GRADLE_JAVA = (
    "> Task :app:compileJava FAILED\n"
    "/work/tree/app/src/main/java/com/acme/Legacy.java:3: error: cannot find symbol\n"
    "    Foo f;\n    ^\n1 error\n\nFAILURE: Build failed with an exception.\n\n"
    "* What went wrong:\nExecution failed for task ':app:compileJava'.\n"
    "> Compilation failed; see the compiler error output for details.\n" + _GRADLE_TRY
)
GRADLE_RESOLUTION = (
    "FAILURE: Build failed with an exception.\n\n* What went wrong:\n"
    "Execution failed for task ':app:compileJava'.\n"
    "> Could not resolve all files for configuration ':app:compileClasspath'.\n"
    "   > Could not find org.example:lib:2.0.\n" + _GRADLE_TRY
)
SBT_COMPILE = (
    "[info] compiling 3 Scala sources to /work/tree/target/scala-2.13/classes ...\n"
    "[error] /work/tree/src/main/scala/example/User.scala:3:30: not found: value nme\n"
    "[error]   def name = nme\n[error]              ^\n[error] one error found\n"
    "[error] (Compile / compileIncremental) Compilation failed\n"
    "[error] Total time: 6 s, completed 1 Jan 2026, 10:00:00\n"
)
_KILLED_WRAPPER = (
    _COMPILER_PLUGIN + "[ERROR] Failure executing javac, but could not parse the error:\n[ERROR] \n"
    "[ERROR] -> [Help 1]\n" + _TRAILER
)
_WRAPPED_RELEASE = (
    _COMPILER_PLUGIN + "[ERROR] Failure executing javac, but could not parse the error:\n"
    "[ERROR] error: release version 25 not supported\n"
    "[ERROR] Usage: javac <options> <source files>\n"
    "[ERROR] use --help for a list of possible options\n[ERROR] -> [Help 1]\n" + _TRAILER
)
_COMPILER_CRASH = (
    "[ERROR] An exception has occurred in the compiler (21.0.13). Please file a bug against "
    "the Java compiler via the Java bug reporting page (https://bugreport.java.com) after "
    "checking the Bug Database (https://bugs.java.com) for duplicates."
)
_WRAPPED_CRASH = (
    _COMPILER_PLUGIN
    + "[ERROR] Failure executing javac, but could not parse the error:\n"
    + _COMPILER_CRASH
    + "\n[ERROR] -> [Help 1]\n"
    + _TRAILER
)
# Each log above, with the fixed line `failure` prints for it (`--dir .`), for the
# records the worker writes (test_code_tier_health.py).
FAILED_LOGS: dict[str, tuple[str, str]] = {
    "maven_compile": (MAVEN_COMPILE, MAVEN_COMPILE_LINE),
    "maven_dependency": (
        MAVEN_DEPENDENCY,
        f">> jvm dependencies unavailable: ./: {_DEPENDENCY_ERROR}",
    ),
    "gradle_kotlin": (
        GRADLE_KOTLIN,
        ">> jvm build failed: ./: e: app/src/main/kotlin/com/acme/Item.kt:7:16 Unresolved "
        "reference 'pricee'.",
    ),
    "gradle_java": (
        GRADLE_JAVA,
        ">> jvm build failed: ./: app/src/main/java/com/acme/Legacy.java:3: error: cannot find "
        "symbol",
    ),
    "gradle_resolution": (
        GRADLE_RESOLUTION,
        ">> jvm dependencies unavailable: ./: Could not resolve all files for configuration "
        "':app:compileClasspath'.",
    ),
    "sbt_compile": (
        SBT_COMPILE,
        ">> jvm build failed: ./: [error] src/main/scala/example/User.scala:3:30: not found: "
        "value nme",
    ),
    "killed_wrapper": (
        _KILLED_WRAPPER,
        ">> jvm build failed: ./ (a JVM the build started was killed): [ERROR] Failure "
        "executing javac, but could not parse the error:",
    ),
    "wrapped_release": (
        _WRAPPED_RELEASE,
        ">> jvm build failed: ./ (the build asks for a JDK the tier does not have): [ERROR] "
        "error: release version 25 not supported",
    ),
    "wrapped_crash": (_WRAPPED_CRASH, f">> jvm build failed: ./: {_COMPILER_CRASH}"),
}


def _failure(
    tmp_path: Path,
    log: str | bytes,
    *,
    d: str = ".",
    files: dict[str, str | bytes] | None = None,
    tree: str = _TREE_DIR,
    rc: int | None = None,
    why: str | None = None,
) -> str:
    """The line `failure` prints for a root at `d` whose build logged `log`, at a commit
    of `files` (one top pom by default)."""
    work = tmp_path / "repo"
    if work.exists():  # a second log for the same commit
        head = _git(work, "rev-parse", "HEAD").decode().strip()
    else:
        head = _commit(work, files or {"pom.xml": _pom("r")})
    path = tmp_path / "build.log"
    if isinstance(log, bytes):
        path.write_bytes(log)
    else:
        path.write_text(log)
    args = ["--repo", str(work), "--commit", head, "--log", str(path), "--dir", d]
    args += ["--paths", str(_nul(tmp_path / "tracked_all.txt", _paths(work, head)))]
    args += ["--tree", tree]
    args += ["--rc", str(rc)] if rc is not None else []
    args += ["--why", why] if why is not None else []
    done = subprocess.run(
        [sys.executable, str(_SCRIPT), "failure", *args], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert len(lines) == 1, done.stdout
    return lines[0]


@pytest.mark.parametrize(
    "case", ["gradle_kotlin", "gradle_java", "gradle_resolution", "sbt_compile"]
)
def test_failure_gradle_and_sbt(tmp_path: Path, case: str) -> None:
    """Gradle's first compiler error, else the line under its "What went wrong" (the
    configuration a resolution failure names); sbt's first [error] line of its last run."""
    log, line = FAILED_LOGS[case]
    assert _failure(tmp_path, log) == line


def test_failure_maven_compile(tmp_path: Path) -> None:
    assert _failure(tmp_path, MAVEN_COMPILE) == MAVEN_COMPILE_LINE


_STACK_TRACE = (
    "org.apache.maven.lifecycle.LifecycleExecutionException: Failed to execute goal "
    "org.apache.maven.plugins:maven-compiler-plugin:3.13.0:compile (default-compile) on "
    "project app: Compilation failure\n"
    "\tat org.apache.maven.lifecycle.internal.MojoExecutor.doExecute2 (MojoExecutor.java:333)\n"
    "Caused by: org.apache.maven.plugin.compiler.CompilationFailureException: Compilation "
    "failure\n"
    "\tat org.apache.maven.plugin.compiler.AbstractCompilerMojo.execute "
    "(AbstractCompilerMojo.java:1219)\n"
)
# Maven's -e, which a repository's .mvn/maven.config can add: the stack trace parts the
# summary from a trailer that holds no line of its own
MAVEN_COMPILE_E = MAVEN_COMPILE.replace(
    "[ERROR] -> [Help 1]\n", f"[ERROR] -> [Help 1]\n{_STACK_TRACE}"
).replace(
    "[ERROR] To see the full stack trace of the errors, re-run Maven with the -e switch.\n", ""
)


@pytest.mark.parametrize(
    ("log", "line"),
    [
        (MAVEN_COMPILE_E, MAVEN_COMPILE_LINE),
        (
            # a line that is no [error] line between the errors and the trailer
            SBT_COMPILE.replace("[error] (Compile", "\n[error] (Compile"),
            FAILED_LOGS["sbt_compile"][1],
        ),
    ],
    ids=["maven_e", "sbt_parted_trailer"],
)
def test_a_run_of_trailer_lines_alone_keeps_the_run_before_it(
    tmp_path: Path, log: str, line: str
) -> None:
    """A run of [ERROR] or [error] lines that holds only its tool's trailer names no
    cause: the last run that holds a line past its trailer still gives it."""
    assert _failure(tmp_path, log) == line


def test_failure_maven_dependency(tmp_path: Path) -> None:
    line = _failure(tmp_path, MAVEN_DEPENDENCY)
    assert line == f">> jvm dependencies unavailable: ./: {_DEPENDENCY_ERROR}"
    assert "[Help" not in line


_SIBLING_FILES: dict[str, str | bytes] = {
    "pom.xml": (
        "<project><groupId>com.acme</groupId><artifactId>parent</artifactId>"
        "<modules><module>core</module></modules></project>\n"
    ),
    "core/pom.xml": (
        "<project><parent><groupId>com.acme</groupId><artifactId>parent</artifactId></parent>"
        "<artifactId>core</artifactId></project>\n"
    ),
    "svc/pom.xml": (
        '<project xmlns="http://maven.apache.org/POM/4.0.0"><groupId>com.acme</groupId>'
        "<artifactId>svc</artifactId></project>\n"
    ),
}
_SIBLING_WHY = "(com.acme:core is built in this repository, not by this root's default build)"


@pytest.mark.parametrize(
    "missing",
    [
        "[ERROR] Failed to execute goal on project svc: Could not resolve dependencies for project "
        "com.acme:svc:jar:1.0: Could not find artifact com.acme:core:jar:1.0-SNAPSHOT in central "
        "(https://repo.maven.apache.org/maven2) -> [Help 1]",
        "[ERROR] Failed to execute goal on project svc: Could not resolve dependencies for project "
        "com.acme:svc:jar:1.0: Failure to find com.acme:core:jar:1.0-SNAPSHOT in "
        "https://repo.maven.apache.org/maven2 was cached in the local repository -> [Help 1]",
        "[ERROR] Failed to execute goal on project svc: Could not resolve dependencies for project "
        "com.acme:svc:jar:1.0: The following artifacts could not be resolved: org.x:y:jar:1, "
        "com.acme:core:jar:1.0-SNAPSHOT: Could not find artifact org.x:y:jar:1 in central -> "
        "[Help 1]",
    ],
)
def test_failure_sibling(tmp_path: Path, missing: str) -> None:
    """An artifact Maven could not find that a tracked pom declares (its groupId, or its
    parent's) is the repository's own: the build's, not a download's."""
    line = _failure(tmp_path, f"{missing}\n{_TRAILER}", d="svc", files=_SIBLING_FILES)
    assert line.startswith(f">> jvm build failed: svc {_SIBLING_WHY}: [ERROR] Failed to execute")
    assert "[Help" not in line


def test_failure_sibling_through_a_parent_pom(tmp_path: Path) -> None:
    """The coordinate a parent POM failure names after its own wording, not the child's
    own coordinate right after "for"."""
    log = (
        "[ERROR] Non-resolvable parent POM for com.acme:svc:1.0: Could not find artifact "
        "com.acme:core:pom:1.0-SNAPSHOT and 'parent.relativePath' points at no local POM\n"
    )
    line = _failure(tmp_path, log, d="svc", files=_SIBLING_FILES)
    assert line.startswith(f">> jvm build failed: svc {_SIBLING_WHY}: ")


def test_failure_registry_artifact_of_the_own_group(tmp_path: Path) -> None:
    """An artifact of the repository's own group that no tracked pom declares, such as a
    BOM released on its own, is a download that failed."""
    log = (
        "[ERROR] Failed to execute goal on project svc: Could not resolve dependencies for project "
        "com.acme:svc:jar:1.0: Could not find artifact com.acme:bom:pom:3 in central "
        "(https://repo.maven.apache.org/maven2) -> [Help 1]\n" + _TRAILER
    )
    line = _failure(tmp_path, log, d="svc", files=_SIBLING_FILES)
    assert line.startswith(">> jvm dependencies unavailable: svc: [ERROR] Failed to execute goal")


def test_failure_gradle_project_path(tmp_path: Path) -> None:
    """A Gradle project of the build itself that could not resolve is the build's."""
    log = (
        "* What went wrong:\nCould not determine the dependencies of task ':app:compileJava'.\n"
        "> Could not resolve all task dependencies for configuration ':app:compileClasspath'.\n"
        "   > Could not resolve project :core.\n" + _GRADLE_TRY
    )
    assert _failure(tmp_path, log) == (
        ">> jvm build failed: ./: Could not determine the dependencies of task ':app:compileJava'."
    )


def test_failure_sbt_resolution(tmp_path: Path) -> None:
    log = (
        "[error] sbt.librarymanagement.ResolveException: Error downloading "
        "org.example:lib_2.13:2.0\n[error]   Not found\n"
        "[error] Total time: 3 s, completed 1 Jan 2026, 10:00:00\n"
    )
    assert _failure(tmp_path, log) == (
        ">> jvm dependencies unavailable: ./: [error] sbt.librarymanagement.ResolveException: "
        "Error downloading org.example:lib_2.13:2.0"
    )


_SEMANTICDB = "(semanticdb-scalac has no release for this Scala version)"


def test_failure_sbt_semanticdb_scalac_unresolved(tmp_path: Path) -> None:
    """sbt's Ivy-style unresolved line for the plugin the tier asks for is the build's
    to change (ThisBuild / semanticdbVersion), not a download to retry."""
    log = (
        "[error] sbt.librarymanagement.ResolveException: unresolved dependency: "
        "org.scalameta#semanticdb-scalac_2.13.99;4.15.2: not found\n"
        "[error] Total time: 3 s, completed 1 Jan 2026, 10:00:00\n"
    )
    assert _failure(tmp_path, log, files={"build.sbt": "x\n"}) == (
        f">> jvm build failed: ./ {_SEMANTICDB}: [error] sbt.librarymanagement.ResolveException: "
        "unresolved dependency: org.scalameta#semanticdb-scalac_2.13.99;4.15.2: not found"
    )


def test_failure_semanticdb_scalac(tmp_path: Path) -> None:
    """A semanticdb-scalac no registry publishes is the build's to change; the same
    artifact whose transfer failed is a download."""
    sbt = (
        "[error] (update) sbt.librarymanagement.ResolveException: Error downloading "
        "org.scalameta:semanticdb-scalac_2.13.99:4.15.2\n"
        "[error]   not found: https://repo1.maven.org/maven2/org/scalameta/"
        "semanticdb-scalac_2.13.99/4.15.2/semanticdb-scalac_2.13.99-4.15.2.pom\n"
    )
    assert _failure(tmp_path, sbt) == (
        f">> jvm build failed: ./ {_SEMANTICDB}: [error] not found: https://repo1.maven.org/"
        "maven2/org/scalameta/semanticdb-scalac_2.13.99/4.15.2/semanticdb-scalac_2.13.99-4.15.2.pom"
    )
    maven = (
        "[ERROR] Failed to execute goal net.alchim31.maven:scala-maven-plugin:4.9.2:compile on "
        "project app: Execution failed: Could not find artifact "
        "org.scalameta:semanticdb-scalac_2.12.99:jar:4.9.9 in central -> [Help 1]\n" + _TRAILER
    )
    assert _failure(tmp_path, maven).startswith(f">> jvm build failed: ./ {_SEMANTICDB}: ")
    transfer = (
        "[ERROR] Failed to execute goal on project app: Could not transfer artifact "
        "org.scalameta:semanticdb-scalac_2.12.99:jar:4.9.9 from/to central: Connection refused\n"
    )
    assert _failure(tmp_path, transfer).startswith(">> jvm dependencies unavailable: ./: ")


def test_failure_threads_before_heap(tmp_path: Path) -> None:
    oom = (
        "java.lang.OutOfMemoryError: unable to create native thread: possibly out of memory or "
        "process/resource limits reached"
    )
    log = f"[INFO] Compiling 3 source files\n{oom}\n\tat java.base/java.lang.Thread.start0\n"
    assert _failure(tmp_path, log) == f">> jvm build failed: ./ (a thread could not start): {oom}"


def test_failure_heap(tmp_path: Path) -> None:
    log = (
        "[INFO] Compiling 812 source files with javac\n"
        "[ERROR] Failed to execute goal on project app: Execution failed: "
        "java.lang.OutOfMemoryError: Java heap space\n" + _TRAILER
    )
    line = _failure(tmp_path, log)
    assert line.startswith(">> jvm build failed: ./ (a JVM ran out of heap): [ERROR] ")
    assert line.endswith("OutOfMemoryError: Java heap space")


@pytest.mark.parametrize(
    "log",
    [
        "There is insufficient memory for the Java Runtime Environment to continue.\n"
        "# Native memory allocation (mmap) failed to map 4294967296 bytes\n",
        "Error occurred during initialization of VM\n"
        "Could not reserve enough space for 4194304KB object heap\n",
    ],
)
def test_failure_reserve(tmp_path: Path, log: str) -> None:
    line = _failure(tmp_path, log)
    assert line.startswith(">> jvm build failed: ./ (a JVM could not reserve its memory): ")
    assert line.endswith(("to continue.", "object heap"))


@pytest.mark.parametrize(
    ("log", "cause"),
    [
        (
            "* What went wrong:\nGradle build daemon disappeared unexpectedly (it may have been "
            "killed or may have crashed)\n" + _GRADLE_TRY,
            "Gradle build daemon disappeared unexpectedly (it may have been killed or may have "
            "crashed)",
        ),
        (_KILLED_WRAPPER, "[ERROR] Failure executing javac, but could not parse the error:"),
        (
            # the COMPILATION ERROR block: javac's own output, if any, unprefixed under it
            "[INFO] -------------------------------------------------------------\n"
            "[ERROR] COMPILATION ERROR :\n"
            "[INFO] -------------------------------------------------------------\n"
            "[ERROR] Failure executing javac, but could not parse the error:\n\n"
            "[INFO] 1 error\n[INFO] BUILD FAILURE\n",
            "[ERROR] Failure executing javac, but could not parse the error:",
        ),
        (
            "> Task :app:compileJava FAILED\n* What went wrong:\nExecution failed for task "
            "':app:compileJava'.\n> Process 'command '/usr/bin/java'' finished with non-zero "
            "exit value 137\n" + _GRADLE_TRY,
            "> Process 'command '/usr/bin/java'' finished with non-zero exit value 137",
        ),
    ],
)
def test_failure_killed_jvm(tmp_path: Path, log: str, cause: str) -> None:
    assert _failure(tmp_path, log) == (
        f">> jvm build failed: ./ (a JVM the build started was killed): {cause}"
    )


@pytest.mark.parametrize(
    "words",
    [
        "No matching toolchains found for requirements: {version=17, vendor=temurin}",
        "Cannot find a Java installation on your machine matching this tasks requirements: "
        "{languageVersion=17, vendor=any vendor, implementation=vendor-specific}",
        "error: release version 25 not supported",
        "Source option 7 is no longer supported. Use 8 or later.",
    ],
)
def test_failure_toolchain(tmp_path: Path, words: str) -> None:
    log = f"[INFO] Compiling 3 source files\n[ERROR] {words}\n" + _TRAILER
    assert _failure(tmp_path, log) == (
        f">> jvm build failed: ./ (the build asks for a JDK the tier does not have): [ERROR] {words}"
    )


# Gradle 8.14.3's words for a toolchain no resolver can provide: the host's OS sits
# between "machine" and "matching", under a dependency line of its own.
_GRADLE_TOOLCHAIN = (
    "> Task :app:checkKotlinGradlePluginConfigurationErrors SKIPPED\n\n"
    "FAILURE: Build failed with an exception.\n\n* What went wrong:\n"
    "Could not determine the dependencies of task ':app:compileJava'.\n"
    "> Could not resolve all dependencies for configuration ':app:compileClasspath'.\n"
    "   > Failed to calculate the value of task ':app:compileJava' property 'javaCompiler'.\n"
    "      > Cannot find a Java installation on your machine (Linux 6.1.0 x86_64) matching: "
    "{languageVersion=17, vendor=any vendor, implementation=vendor-specific, "
    "nativeImageCapable=false}. Toolchain download repositories have not been configured.\n"
    + _GRADLE_TRY
)


@pytest.mark.parametrize(
    ("log", "cause"),
    [
        (
            _GRADLE_TOOLCHAIN,
            "> Cannot find a Java installation on your machine (Linux 6.1.0 x86_64) matching: "
            "{languageVersion=17, vendor=any vendor, implementation=vendor-specific, "
            "nativeImageCapable=false}. Toolchain download repositories have not been "
            "configured.",
        ),
        (
            "* What went wrong:\nExecution failed for task ':app:compileJava'.\n"
            "> Error while evaluating property 'javaCompiler' of task ':app:compileJava'.\n"
            "   > Cannot find a Java installation on your machine matching this tasks "
            "requirements: {languageVersion=17, vendor=any vendor, implementation=vendor-"
            "specific} for LINUX on x86_64.\n"
            "      > No locally installed toolchains match and toolchain download "
            "repositories have not been configured.\n" + _GRADLE_TRY,
            "> Cannot find a Java installation on your machine matching this tasks "
            "requirements: {languageVersion=17, vendor=any vendor, implementation=vendor-"
            "specific} for LINUX on x86_64.",
        ),
    ],
    ids=["gradle-8.14", "gradle-8.5"],
)
def test_failure_gradle_toolchain(tmp_path: Path, log: str, cause: str) -> None:
    """A Gradle build whose toolchain no resolver provides names the JDK why, not the
    dependency line Gradle puts above it."""
    assert _failure(tmp_path, log) == (
        f">> jvm build failed: ./ (the build asks for a JDK the tier does not have): {cause}"
    )


def test_failure_javac_wrapper_with_a_release_message(tmp_path: Path) -> None:
    """Maven's javac wrapper comes around javac's own words: a release message under it
    is the JDK's why, not a killed JVM's."""
    assert _failure(tmp_path, _WRAPPED_RELEASE) == FAILED_LOGS["wrapped_release"][1]


def test_failure_javac_wrapper_with_a_compiler_crash(tmp_path: Path) -> None:
    """A javac crash under the wrapper names no class: the build's, with javac's line."""
    assert _failure(tmp_path, _WRAPPED_CRASH) == f">> jvm build failed: ./: {_COMPILER_CRASH}"


def test_failure_otherwise_last_line(tmp_path: Path) -> None:
    assert _failure(tmp_path, "building\nstill building\n\nKilled\n\n") == (
        ">> jvm build failed: ./: Killed"
    )


def test_failure_exit_and_recorded_why(tmp_path: Path) -> None:
    """A sandbox limit's exit, or a why the harness recorded, names the why alone."""
    assert _failure(tmp_path, MAVEN_COMPILE, d="a", rc=152) == (
        ">> jvm build failed: a (exit 152: a process used its CPU time limit, "
        "LOOM_CODE_SANDBOX_CPU_SECONDS)"
    )
    assert _failure(tmp_path, MAVEN_COMPILE, d="a", rc=137) == (
        ">> jvm build failed: a (exit 137: killed, often out of memory; "
        "LOOM_CODE_SCIP_JVM_HEAP_MB, LOOM_CODE_SANDBOX_MEMORY_MB)"
    )
    assert _failure(tmp_path, "", d="a", rc=0, why="scip-java wrote no index") == (
        ">> jvm build failed: a (scip-java wrote no index)"
    )


def test_failure_cleaning(tmp_path: Path) -> None:
    """The tree's path goes, as given and as its links resolve; Maven's `-> [Help n]`
    goes; each run of whitespace is one space."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "tree"
    link.symlink_to(real)
    log = (
        f"[ERROR] file://{link}/a/B.java  and\t\t{real}/a/C.java   and {link}/a/D.java "
        "-> [Help 1]\n"
    )
    line = _failure(tmp_path, log, tree=f"{link}/")
    assert line == ">> jvm build failed: ./: [ERROR] a/B.java and a/C.java and a/D.java"
    assert str(tmp_path) not in line


def test_failure_escapes_what_is_not_printable(tmp_path: Path) -> None:
    """A log line that is not UTF-8 or holds a control character prints escaped: no
    log forges a line of its own."""
    log = b"[ERROR] bad \xff byte \x1b[31m red\r\n"
    line = _failure(tmp_path, log)
    assert "\x1b" not in line and "\r" not in line
    assert line.startswith(">> jvm build failed: ./: [ERROR] bad ")


def test_failure_cut(tmp_path: Path) -> None:
    """A long directory keeps its last 60 characters and a long cause its end: the line
    is at most 450 characters, the reason a tool puts last kept."""
    d = "/".join(["segment" + str(n).zfill(2) for n in range(25)])[:200]
    cause = "x" * 1990 + " the reason"
    line = _failure(tmp_path, cause + "\n", d=d)
    assert len(line) == jvm_roots.LINE_CHARS
    assert line.startswith(f">> jvm build failed: …{d[-60:]}: …")
    assert line.endswith("the reason")


def test_failure_reads_the_whole_log(tmp_path: Path) -> None:
    """The cause comes from the whole log, however long, and a line longer than the
    piece read at once is several, never all of the log in memory."""
    tail = "".join(f"[INFO] line {n}\n" for n in range(5000))
    assert _failure(tmp_path, MAVEN_COMPILE + tail) == MAVEN_COMPILE_LINE
    long_line = "y" * (3 * jvm_roots.LOG_LINE_BYTES) + "\n"
    assert _failure(tmp_path, long_line + MAVEN_COMPILE) == MAVEN_COMPILE_LINE


def test_failure_unreadable_log(tmp_path: Path) -> None:
    work = tmp_path / "repo"
    head = _commit(work, {"pom.xml": _pom("r")})
    done = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "failure",
            "--paths",
            str(_nul(tmp_path / "tracked_all.txt", _paths(work, head))),
            "--repo",
            str(work),
            "--commit",
            head,
            "--log",
            str(tmp_path / "missing.log"),
            "--dir",
            ".",
            "--tree",
            _TREE_DIR,
        ],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2
    assert "cannot read" in done.stderr


def test_fixed_line_markers_are_the_ones_the_record_reads() -> None:
    from server.code.domain.index import tier_health

    for marker in (jvm_roots.BUILD_FAILED, jvm_roots.UNAVAILABLE):
        assert tier_health._jvm_line(f"{marker}a (why): cause") == "a (why): cause"


def test_note_line_fits_the_record(tmp_path: Path) -> None:
    """The note lines' entries stay within 550 characters: the first root whole, its
    directory's end kept; the sources under no root with their count and their first
    path's end; the roots not named counted, so the entries survive the 600 characters
    a record keeps."""
    from datetime import UTC, datetime

    from server.code.domain.index import tier_health

    dirs = [f"g{n}/" + "d" * 117 for n in range(1, 8)]
    files: dict[str, str | bytes] = {f"{d}/build.gradle": "x\n" for d in dirs}
    files |= {f"{d}/src/main/java/A.java": "class A {}\n" for d in dirs}
    loose = ["a" + "p" * 140 + "/Main.java", "zz/One.java", "zz/Two.java"]
    files |= {path: "class M {}\n" for path in loose}
    for case, extra in (("nothing", {}), ("left_out", {"svc/pom.xml": _pom("s")})):
        if extra:
            extra |= {"svc/src/main/java/S.java": "class S {}\n"}
        (tmp_path / case).mkdir()
        tree = _Tree(tmp_path / case, files | extra)
        line = tree.lines()[-1]
        prefix = jvm_roots.NOTHING_BUILT if case == "nothing" else jvm_roots.LEFT_OUT
        assert line.startswith(prefix)
        entries = line.removeprefix(prefix)
        assert len(entries) <= jvm_roots.NOTE_CHARS
        no_root = (
            "3 sources in no build root (no pom.xml, Gradle or sbt build file above them; "
            f"first: …{loose[0][-60:]})"
        )
        assert entries.endswith(f"; {no_root}")
        # the reason holds "; " too: an entry starts at a cut directory or a count
        parts = re.split(r"; (?=…|and )", entries.removesuffix(f"; {no_root}"))
        assert parts[0] == f"…{dirs[0][-60:]} (gradle: {_NO_WRAPPER})"
        named = [p for p in parts if p.endswith(f"(gradle: {_NO_WRAPPER})")]
        more = [p for p in parts if p.startswith("and ")]
        assert len(more) == 1 and more[0].endswith(" more roots")
        assert len(named) + int(more[0].split()[1]) == 7
        assert all(p.endswith(")") or p.startswith("and ") for p in parts)
        now = datetime(2026, 1, 1, tzinfo=UTC)
        kind = "jvm_not_built" if case == "nothing" else "jvm_partly_built"
        assert tier_health.unavailable(None, "jvm", entries, now, kind=kind).error == entries


# ---- the root rules: a note is rebuilt when they rise ------------------------------------

_BEGIN = "# root rules: begin\n"
_END = "# root rules: end\n"

# ROOT_RULES and the digest of the block it counts. An edit to the block fails
# test_root_rules_pinned until the new digest is recorded here; raise ROOT_RULES with it
# when a root an earlier release skipped can now build, or a skip reason changed.
PINNED = (3, "7cf78351172e25cc71fb46e98af22ee072079b7f3acaa225466357f04369f03a")


def _rules_digest(text: str) -> str:
    """The sha256 of the text between the root rules' markers."""
    start = text.index(_BEGIN) + len(_BEGIN)
    return hashlib.sha256(text[start : text.index(_END, start)].encode()).hexdigest()


def test_root_rules_pinned() -> None:
    rules, digest = PINNED
    assert jvm_roots.ROOT_RULES == rules
    assert _rules_digest(_SCRIPT.read_text()) == digest, (
        "the root rules block of jvm_roots.py changed: record its new digest in PINNED, "
        "and raise ROOT_RULES with it when a root an earlier release skipped can now "
        "build or a skip reason changed, so the worker rebuilds the roots its notes name"
    )


def _defined(node: ast.stmt) -> set[str]:
    """The module-level names a statement defines; an import defines none here."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return {node.name}
    targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
    return {n.id for t in targets if t is not None for n in ast.walk(t) if isinstance(n, ast.Name)}


def _free_names(node: ast.stmt) -> set[str]:
    """The names `node` reads that it does not bind itself: its arguments, assignments,
    loop and comprehension targets are its own."""
    names = [n for n in ast.walk(node) if isinstance(n, ast.Name)]
    bound = {n.id for n in names if isinstance(n.ctx, ast.Store)}
    for args in (n for n in ast.walk(node) if isinstance(n, ast.arguments)):
        extra = [a for a in (args.vararg, args.kwarg) if a is not None]
        bound |= {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs, *extra)}
    return {n.id for n in names if isinstance(n.ctx, ast.Load)} - bound


def _names_outside_the_block(text: str) -> set[str]:
    """The module-level definitions outside the block that a definition inside it reads."""
    lines = text.splitlines()
    begin, end = lines.index(_BEGIN.strip()) + 1, lines.index(_END.strip()) + 1
    inside: list[ast.stmt] = []
    outside: set[str] = set()
    for node in ast.parse(text).body:
        if begin < node.lineno and (node.end_lineno or node.lineno) < end:
            inside.append(node)
        else:
            outside |= _defined(node)
    own = set().union(*(_defined(node) for node in inside))
    return set().union(*(_free_names(node) for node in inside)) & (outside - own)


def test_root_rules_block_is_closed() -> None:
    """Everything a definition in the block reads is defined in it, so the digest covers
    every rule a root's status depends on."""
    text = _SCRIPT.read_text()
    assert _names_outside_the_block(text) == set()
    # is_resource moved below the block: reactor_langs reads it from outside
    tree = ast.parse(text)
    [node] = [n for n in tree.body if getattr(n, "name", "") == "is_resource"]
    source = ast.get_source_segment(text, node)
    assert source is not None
    moved = text.replace(source + "\n", "", 1).replace(_END, _END + "\n" + source + "\n", 1)
    assert _names_outside_the_block(moved) == {"is_resource"}
    # a helper after the block that find_roots calls
    call = "    candidates: dict[str, set[str]] = {}\n"
    assert call in text
    helper = text.replace(call, "    candidates: dict[str, set[str]] = _fresh()\n", 1).replace(
        _END, _END + "\ndef _fresh() -> dict[str, set[str]]:\n    return {}\n", 1
    )
    assert _names_outside_the_block(helper) == {"_fresh"}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('parts[i + 2] == "resources"', 'parts[i + 2] == "res"'),
        ('"{*}subprojects/{*}subproject"', '"{*}projects/{*}project"'),
    ],
    ids=["is_resource", "reactor_dirs"],
)
def test_an_is_resource_edit_fails_the_pin(old: str, new: str) -> None:
    """An edit to a rule inside the block changes its digest, so test_root_rules_pinned
    fails on it until the digest, and the rules, are recorded again."""
    text = _SCRIPT.read_text()
    assert text.count(old) == 1
    assert _rules_digest(text.replace(old, new)) != PINNED[1]
