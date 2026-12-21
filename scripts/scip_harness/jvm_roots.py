#!/usr/bin/env python3
"""The build roots of a JVM tree at one commit, and what a pass builds, re-reads and
retires because of them.

A build root is a directory that holds a root file of a build tool (`pom.xml`, a Gradle
settings or build script, `build.sbt`) and has no ancestor directory holding one of any
tool: roots are top-most across tools. A directory with a path segment named `src` is
never a root, so a test project or a sample a build keeps as data is never built. A root
builds or is skipped with a reason, and a source belongs to the deepest root above it, or
to none. A source no root that builds owns, or that its root's build does not index, gets
no compiler rows: the harness retires it.

Every list read or written is NUL-separated, as `lib.sh` `git_paths` writes them, and every
list written is in byte order (`LC_ALL=C sort -z`), so the harness reads it with `comm -z`.
`--kept FILE` names the tracked paths the entry keeps: a source not on it is dropped from
the paths and from the window's changed list as they are read, so it belongs to no root,
re-reads none and counts in no note line. Deletions are not filtered (the list holds paths
at the commit, which a deleted path never is), and build files stay, so roots are found
from every tracked path. Without `--kept` every source is kept. The commit is read through
git, never a worktree, so roots and the window are known before any tree exists.

A Maven root builds its default reactor: the poms its own pom reaches through `<modules>`
and Maven 4's `<subprojects>`, never through a profile. One whose reactor holds no Java or
Scala source outside `src/<set>/resources/` is skipped, since no build of it would write a
document; Kotlin under Maven is not indexed, and the note line counts it. `langs` says
which of the two a root's reactor holds, so the harness picks scip-java or a plain Maven
build; `touched` names the roots a pass builds. A Gradle root builds through its own
wrapper, Gradle 8.5 or newer, with Java or Kotlin outside its resources, `buildSrc/` and
the builds its settings file includes; an Android build and one with Scala alone are
skipped. `gradle-jvmargs` prints the `org.gradle.jvmargs` a root's gradle.properties sets
at the commit, which the harness keeps in the Gradle user home it writes. An sbt root
builds with Scala outside its `project/` and resources, the only sources its build
documents, unless its `project/build.properties` pins an sbt older than 1.9.0 (a
pre-release of 1.9.0 included), sbt 2 or later, or a value that does not read as a
release. A root whose tool `--missing` names (not on the job's PATH) is skipped for it.

`failure` prints a failed root's fixed line: its marker by what the root's whole log says
(a download that failed, or a build that did), the root, why when the log's own words say
(memory, threads, a JDK, a JVM killed, semanticdb-scalac, an artifact the repository
builds elsewhere), and the line of the log that says it, cut so that the last fixed line
and the closing line fit the end of the output a tier-health record keeps.

    jvm_roots.py roots --repo DIR --commit SHA --paths FILE [--kept FILE] --out FILE
        [--missing TOOL,...]
    jvm_roots.py expand --roots FILE --paths FILE [--kept FILE] --changed FILE --deleted FILE
    jvm_roots.py sources --paths FILE [--kept FILE] --out FILE
    jvm_roots.py modules --roots FILE --paths FILE [--kept FILE] --out FILE [--only FILE]
    jvm_roots.py touched --roots FILE --list FILE --out FILE
    jvm_roots.py langs --repo DIR --commit SHA --paths FILE [--kept FILE] --root DIR
    jvm_roots.py shown --list FILE
    jvm_roots.py failure --repo DIR --commit SHA --paths FILE [--kept FILE] --log FILE
        --dir DIR --tree DIR [--rc N] [--why TEXT]
    jvm_roots.py gradle-jvmargs --repo DIR --commit SHA --dir DIR

Exit 0, or 2 for a usage error or an unreadable list (`jvm_roots: <message>` on stderr).
Standard library only.
"""

from __future__ import annotations

import argparse
import io
import os
import posixpath
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from types import TracebackType
from typing import IO, NamedTuple

# root rules: begin
# Everything a root's status or skip reason depends on, counted by ROOT_RULES. A
# release that changes which roots build, or why one is skipped, raises it, and the
# worker then rebuilds every root of an entry whose note was written under lower
# rules. tests/unit/test_jvm_roots.py pins this block's digest, and fails when a
# definition here names a module-level one outside it.
ROOT_RULES = 3
TOOLS: tuple[str, ...] = ("maven", "gradle", "sbt")  # scip-java's own detection order
ROOT_FILES: dict[str, tuple[str, ...]] = {
    "maven": ("pom.xml",),
    "gradle": ("settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts"),
    "sbt": ("build.sbt",),
}
ROOT_FILE_TOOL: dict[str, str] = {name: tool for tool in TOOLS for name in ROOT_FILES[tool]}
SUFFIXES: tuple[str, ...] = (".java", ".kt", ".scala")
READ_LIMIT = 1 << 20  # a larger blob reads as None (CommitReader applies it)
# The first Gradle that runs on JDK 21, the tier's JDK.
GRADLE_FLOOR = (8, 5)
# The distribution a Gradle wrapper downloads, by its file name. A major or minor of
# more than six digits reads as no version.
GRADLE_DIST = re.compile(
    r"gradle-(\d{1,6})\.(\d{1,6})(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?-(?:bin|all)\.zip"
)
# The Android Gradle plugin's ids: the image has no Android SDK to build with.
ANDROID_PLUGIN = re.compile(r"com\.android\.(?:application|library|test|dynamic-feature)")
# A build a Gradle settings file includes by a literal directory; a computed one is not read.
INCLUDE_BUILD = re.compile(r"""includeBuild\s*\(?\s*["']([^"'\n]+)["']""")
# sbt 1.9.0 is the first whose meta-build runs on Scala 2.12.18, the first 2.12 that runs
# on JDK 21; a root that pins no version runs on the tier's own launcher
SBT_FLOOR: tuple[int, int, int] = (1, 9, 0)
# not a setting: no sbt release is longer, and a note names an unreadable value cut to it
SBT_PIN_CHARS = 20
_SBT_MAJOR = re.compile(r"([0-9]+)\.")
# a release, and the qualifier of a pre-release (`-RC1`, `-M1`), which comes before it
_SBT_RELEASE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(-[0-9A-Za-z.-]+)?")


class Root(NamedTuple):
    tool: str
    dir: str  # "." for the repository root
    skip: str  # "" when the root builds
    included: tuple[str, ...] = ()  # a Gradle root's includeBuild directories, root-relative


def is_source(path: str) -> bool:
    return path.lower().endswith(SUFFIXES)


def is_kotlin(path: str) -> bool:
    """Whether `path` is a Kotlin source, which scip-java indexes through Gradle alone."""
    return path.lower().endswith(".kt")


def relative(d: str, path: str) -> str:
    """`path`, which the directory `d` holds, relative to it ("." holds every path)."""
    return path if d == "." else path[len(d) + 1 :]


def is_resource(path: str) -> bool:
    """Whether `path` sits under a `src/<set>/resources/` directory, whose files Maven,
    Gradle and sbt copy and never compile: a root's languages leave it out, while it is
    still a source for the window and the retirement."""
    parts = path.split("/")[:-1]
    return any(parts[i] == "src" and parts[i + 2] == "resources" for i in range(len(parts) - 2))


def owner(roots: Mapping[str, Root], path: str) -> Root | None:
    """The deepest root whose dir holds `path` ("." holds every path); `roots` by dir."""
    d = path
    while d:
        d = d.rpartition("/")[0]
        if (root := roots.get(d or ".")) is not None:
            return root
    return None


def _bytes(path: str) -> bytes:
    """A name's bytes, the order every list is written in; a name that is not UTF-8 (a
    hand-written kept list) keeps its own bytes."""
    return path.encode("utf-8", "surrogateescape")


def _under(path: str, dirs: Container[str]) -> bool:
    """Whether a directory in `dirs` holds `path` ("." holds every path)."""
    parts = path.split("/")
    return "." in dirs or any("/".join(parts[:i]) in dirs for i in range(1, len(parts)))


def find_roots(
    paths: Sequence[str], read: Callable[[str], str | None], missing: frozenset[str] = frozenset()
) -> list[Root]:
    """Top-most roots across tools, sorted by dir. A directory holding root files of
    several tools takes the first of TOOLS. `read(path)` gives a tracked file's text at
    the commit, or None: the maven skip reads the poms of a root's default reactor, the
    gradle skip its wrapper and build scripts, the sbt skip its project/build.properties.
    `missing` holds the build tools not on the job's PATH: a root its tool's own check
    lets build is skipped for it."""
    candidates: dict[str, set[str]] = {}
    for path in paths:
        d, _, base = path.rpartition("/")
        tool = ROOT_FILE_TOOL.get(base)
        if tool is not None and "src" not in d.split("/"):
            candidates.setdefault(d or ".", set()).add(tool)
    found = []
    for d, tools in candidates.items():
        if d != "." and _under(d, candidates):
            continue
        found.append(Root(next(t for t in TOOLS if t in tools), d, ""))
    found.sort(key=lambda root: _bytes(root.dir))
    # each root's own paths, read once: roots are top-most, so a path has one owner
    owned: dict[str, list[str]] = {root.dir: [] for root in found}
    dirs = {root.dir: root for root in found}
    for path in paths:
        if (root := owner(dirs, path)) is not None:
            owned[root.dir].append(path)
    checked = []
    for root in found:
        if root.tool == "gradle":
            root = root._replace(included=included_builds(root.dir, read))
        checked.append(root._replace(skip=_skip(root, owned[root.dir], read, missing)))
    return checked


def _skip(
    root: Root, paths: Sequence[str], read: Callable[[str], str | None], missing: frozenset[str]
) -> str:
    """Why `root`, given its own paths, is skipped, or "": its tool's own check, then its
    tool missing from the job's PATH."""
    if root.tool == "maven":
        skip = maven_skip(root, paths, read)
    elif root.tool == "gradle":
        skip = gradle_skip(root, paths, read)
    else:
        skip = sbt_skip(root, paths, read)
    if not skip and root.tool in missing:
        skip = f"{root.tool} is not installed for the tier; LOOM_CODE_SCIP_JVM_BIN_DIR"
    return skip


def _pom_dirs(root: Root, paths: Sequence[str]) -> set[str]:
    """The directories under `root` that hold a tracked pom.xml."""
    top = "" if root.dir == "." else root.dir + "/"
    return {
        d or "."
        for d, _, base in (path.rpartition("/") for path in paths if path.startswith(top))
        if base == "pom.xml"
    }


def reactor_dirs(root: Root, poms: set[str], read: Callable[[str], str | None]) -> set[str]:
    """The directories of `root`'s default reactor: `root.dir`, and each directory in
    `poms` (`_pom_dirs(root, paths)`) that a reached pom names through `modules/module` or
    Maven 4's `subprojects/subproject`, never through `profiles`. An entry names a
    directory, or a pom file whose directory counts, relative to the pom that lists it;
    one outside the root or without a tracked pom.xml is left out, and a pom that does not
    parse, or cannot be read, lists nothing."""
    reactor, todo = {root.dir}, [root.dir]
    while todo:
        d = todo.pop()
        text = read("pom.xml" if d == "." else f"{d}/pom.xml")
        try:
            project = ET.fromstring(text) if text is not None else None
        except ET.ParseError:
            project = None
        if project is None:
            continue
        for entry in (
            *project.iterfind("{*}modules/{*}module"),
            *project.iterfind("{*}subprojects/{*}subproject"),
        ):
            name = posixpath.normpath(
                posixpath.join("" if d == "." else d, (entry.text or "").strip())
            )
            if name.endswith(".xml"):
                name = posixpath.dirname(name) or "."
            if name in poms and name not in reactor:
                reactor.add(name)
                todo.append(name)
    return reactor


def reactor_langs(root: Root, paths: Sequence[str], read: Callable[[str], str | None]) -> set[str]:
    """The languages ("java", "scala") of the sources outside resources whose deepest pom
    directory under the root is in its default reactor (`reactor_dirs`): `langs` prints
    them, and `maven_skip` skips a root where they are empty."""
    poms = _pom_dirs(root, paths)
    reactor = reactor_dirs(root, poms, read)
    langs: set[str] = set()
    for path in paths:
        if not is_source(path) or is_kotlin(path):  # Kotlin is not indexed under Maven
            continue
        lang = path.rpartition(".")[2].lower()  # "java" or "scala", as SUFFIXES has it
        if lang in langs or is_resource(path):
            continue
        d = path.rpartition("/")[0] or "."
        while d not in poms and d not in (root.dir, "."):
            d = d.rpartition("/")[0] or "."
        if d in reactor:
            langs.add(lang)
            if len(langs) == 2:
                break
    return langs


def maven_skip(root: Root, paths: Sequence[str], read: Callable[[str], str | None]) -> str:
    """Why the maven `root`, given its own paths, is skipped, or "": its default reactor
    holds no Java or Scala source outside resources while it owns a source (Kotlin under
    Maven, Java only in modules a profile adds, Java only as resources), so no build of it
    would write a document. A root that owns a Kotlin source is told Kotlin is not
    indexed under Maven."""
    if any(is_source(path) for path in paths) and not reactor_langs(root, paths, read):
        reason = "no Java or Scala source in its default reactor"
        return (
            f"{reason}; Kotlin under Maven is not indexed" if any(map(is_kotlin, paths)) else reason
        )
    return ""


def property_value(text: str, key: str) -> str | None:
    """The value of `key` in the text of a Java properties file, as the file writes it: a
    line that ends in an odd number of backslashes goes on in the next one, whose leading
    whitespace is dropped, and escapes are kept; the last of several; None without it."""
    found, lines = None, iter(re.split(r"\r\n|\r|\n", text))
    for natural in lines:
        line = natural.lstrip(" \t\f")
        if not line or line[0] in "#!":
            continue
        while (len(line) - len(line.rstrip("\\"))) % 2:
            line = line[:-1] + next(lines, "").lstrip(" \t\f")
        # the key ends at its first separator, `=`, `:` or whitespace, that no `\` escapes
        end = 0
        while end < len(line) and line[end] not in "=: \t\f":
            end += 2 if line[end] == "\\" else 1
        rest = line[end:].lstrip(" \t\f")
        if line[:end] == key:
            found = (rest[1:] if rest[:1] in ("=", ":") else rest).lstrip(" \t\f")
    return found


def included_builds(d: str, read: Callable[[str], str | None]) -> tuple[str, ...]:
    """The directories the settings file of the Gradle root at `d` (settings.gradle.kts,
    else settings.gradle) includes builds from, `pluginManagement`'s included, each
    relative to the root, in the file's order. One outside the root is left out, and a
    computed argument (`includeBuild(file("x"))`) is not read."""
    top = "" if d == "." else d + "/"
    text = read(f"{top}settings.gradle.kts")
    if text is None:
        text = read(f"{top}settings.gradle")
    out: dict[str, None] = {}
    for found in INCLUDE_BUILD.finditer(text or ""):
        name = posixpath.normpath(found[1].strip())
        if name not in (".", "..") and not name.startswith(("../", "/")):
            out.setdefault(name)
    return tuple(out)


def gradle_version(d: str, read: Callable[[str], str | None]) -> tuple[int, int] | None:
    """(major, minor) of the Gradle the wrapper of the root at `d` downloads, read from
    the distributionUrl of its gradle/wrapper/gradle-wrapper.properties; None when that
    names no Gradle distribution."""
    top = "" if d == "." else d + "/"
    text = read(f"{top}gradle/wrapper/gradle-wrapper.properties")
    url = property_value(text, "distributionUrl") if text is not None else None
    found = GRADLE_DIST.search(url) if url else None
    return (int(found[1]), int(found[2])) if found else None


def is_android(root: Root, paths: Sequence[str], read: Callable[[str], str | None]) -> bool:
    """Whether a build script, settings file or `gradle/*.versions.toml` catalog among the
    root's own paths names an Android Gradle plugin. A script under a `src` directory is
    data, as for `find_roots`, and not read."""
    for path in paths:
        rel = relative(root.dir, path)
        catalog = (
            rel.startswith("gradle/") and rel.count("/") == 1 and rel.endswith(".versions.toml")
        )
        script = path.endswith((".gradle", ".gradle.kts")) and "src" not in rel.split("/")[:-1]
        if catalog or script:
            text = read(path)
            if text is not None and ANDROID_PLUGIN.search(text):
                return True
    return False


def gradle_compiles(root: Root, path: str) -> bool:
    """Whether the Gradle `root`'s build indexes the source at `path`: Java or Kotlin,
    outside `src/<set>/resources/` and the build logic of `buildSrc/` and the included
    builds, which `scipCompileAll` never compiles. A root with none such is skipped:
    scip-java fails a Gradle build that wrote class files and no SCIP shard."""
    rel = relative(root.dir, path)
    return (
        path.lower().endswith((".java", ".kt"))
        and not is_resource(path)
        and not rel.startswith(("buildSrc/", *(f"{d}/" for d in root.included)))
    )


def gradle_skip(root: Root, paths: Sequence[str], read: Callable[[str], str | None]) -> str:
    """Why the gradle `root`, given its own paths, is skipped, or "": the first of no
    wrapper (Gradle is not in the image), no readable Gradle version, a Gradle older than
    8.5, an Android build, and no Java or Kotlin source its build indexes (Scala alone
    under Gradle, which scip-java does not index there)."""
    if ("gradlew" if root.dir == "." else f"{root.dir}/gradlew") not in paths:
        return "no gradlew wrapper; Gradle is not installed for the tier"
    version = gradle_version(root.dir, read)
    if version is None:
        return "no readable Gradle version in gradle-wrapper.properties"
    if version < GRADLE_FLOOR:
        older, floor = (".".join(map(str, v)) for v in (version, GRADLE_FLOOR))
        return f"Gradle {older} is older than {floor}, the first Gradle that runs on JDK 21"
    if is_android(root, paths, read):
        return "an Android build; the image has no Android SDK"
    if not any(gradle_compiles(root, path) for path in paths):
        return "no Java or Kotlin source; Scala under Gradle is not indexed"
    return ""


def sbt_version(text: str) -> str | None:
    """The `sbt.version` a project/build.properties pins, read as Java properties
    (`property_value`) and stripped of surrounding whitespace; None when it pins none."""
    v = property_value(text, "sbt.version")
    return v.strip() if v is not None else None


def sbt_compiles(root: Root, path: str) -> bool:
    """Whether the sbt `root`'s build indexes the source at `path`: Scala outside
    `src/<set>/resources/` and the root's `project/`, the meta-build, which the harness
    does not convert. SemanticDB is on for scalac alone, so Java in an sbt build is not
    indexed."""
    return (
        path.lower().endswith(".scala")
        and not is_resource(path)
        and not relative(root.dir, path).startswith("project/")
    )


def sbt_skip(root: Root, paths: Sequence[str], read: Callable[[str], str | None]) -> str:
    """Why the sbt `root`, given its own paths, is skipped, or "": the sbt its
    project/build.properties pins (`sbt_pin_skip`), then a root that owns a source but
    none its build indexes (`sbt_compiles`: Java alone, or Scala only in the meta-build).
    A root that pins no sbt builds on the tier's launcher."""
    text = read(f"{'' if root.dir == '.' else root.dir + '/'}project/build.properties")
    v = sbt_version(text) if text is not None else None
    if v is not None and (skip := sbt_pin_skip(v)):
        return skip
    if any(map(is_source, paths)) and not any(sbt_compiles(root, path) for path in paths):
        return "no Scala source outside project/ and resources; Java under sbt is not indexed"
    return ""


def sbt_pin_skip(v: str) -> str:
    """Why a root that pins sbt `v` is skipped, or "": `v` is not 1.x, is older than
    SBT_FLOOR, or does not read as a release. A pre-release of SBT_FLOOR (`1.9.0-RC1`)
    counts as older: it comes before the release."""
    if len(v) <= SBT_PIN_CHARS:
        if (major := _SBT_MAJOR.match(v)) is not None and int(major[1]) > 1:
            return f"sbt {int(major[1])} is not supported"
        if (release := _SBT_RELEASE.fullmatch(v)) is not None:
            nums = tuple(map(int, release.groups()[:3]))
            if nums < SBT_FLOOR or (nums == SBT_FLOOR and release[4]):
                floor = ".".join(map(str, SBT_FLOOR))
                return f"sbt {v} is older than {floor}, the first sbt that runs on JDK 21"
            return ""
    return f"unreadable sbt.version {v[:SBT_PIN_CHARS]!r}"


def missing_tools(listed: str) -> frozenset[str]:
    """The build tools `--missing` names, comma-separated: those not on the job's PATH."""
    return frozenset(filter(None, listed.split(",")))


# root rules: end


# The note lines run_jvm_delta.sh prints, which the worker reads (scip_jvm_delta.NOTES).
NOTHING_BUILT = ">> jvm: no build root builds this tree: "
LEFT_OUT = ">> jvm: sources left out of the build: "
# not a setting: the roots of each kind a note line names before it counts the rest
NAMED_ROOTS = 5
# not a setting: a note line's entries, the note's whole text, stay inside the 600
# characters a tier-health record keeps
NOTE_CHARS = 550
# not a setting: a directory or path a note or fixed line names keeps its last 60
# characters, so a long name pushes no other entry or cause out of the record
SHOWN_CHARS = 60


class ListError(Exception):
    """A list or the commit that cannot be read: exit 2."""


class CommitReader:
    """Tracked files' text at one commit, through one `git cat-file --batch` process
    started on the first read: a large tree has thousands of build files, and one git
    process per file would spend most of a pass starting git. It only reads, so it runs
    where the repository's `.git` is read-only."""

    def __init__(self, repo: str, commit: str) -> None:
        self._repo, self._commit = repo, commit
        self._git: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> CommitReader:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None
    ) -> None:
        if self._git is not None:
            self._git.communicate()  # closes its input; git ends at the end of it

    def _pipes(self) -> tuple[IO[bytes], IO[bytes]]:
        if self._git is None:
            try:
                self._git = subprocess.Popen(
                    ["git", "-C", self._repo, "cat-file", "--batch"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                )
            except OSError as e:
                raise ListError(f"cannot start git: {e}") from e
        assert self._git.stdin is not None and self._git.stdout is not None
        return self._git.stdin, self._git.stdout

    def read(self, path: str) -> str | None:
        """`path`'s text at the commit, read as UTF-8 (`read_bytes`)."""
        data = self.read_bytes(path)
        return data.decode("utf-8", "replace") if data is not None else None

    def read_bytes(self, path: str) -> bytes | None:
        """`path`'s bytes at the commit; None when the commit has no blob there, the blob
        is above READ_LIMIT (read and dropped, so the stream stays in step), or the name
        holds a newline, which a batch line cannot carry and no build file's name does."""
        if "\n" in path:
            return None
        stdin, stdout = self._pipes()
        try:
            stdin.write(f"{self._commit}:{path}\n".encode("utf-8", "surrogateescape"))
            stdin.flush()
        except OSError as e:
            raise ListError(f"git cat-file in {self._repo} stopped: {e}") from e
        header = stdout.readline()
        if not header.endswith(b"\n"):
            raise ListError(f"git cat-file in {self._repo} stopped reading {self._commit}")
        fields = header.split()
        # "<oid> <type> <size>"; any other line ("<name> missing", "ambiguous") has no body
        if len(fields) != 3 or not fields[2].isdigit():
            return None
        size = int(fields[2])
        keep = size <= READ_LIMIT and fields[1] == b"blob"
        body, got = b"", 0
        for left in range(size + 1, 0, -READ_LIMIT):  # the body and its closing newline
            chunk = stdout.read(min(left, READ_LIMIT))
            got += len(chunk)
            body += chunk if keep else b""
        if got != size + 1:
            raise ListError(f"git cat-file in {self._repo} stopped reading {self._commit}:{path}")
        return body[:size] if keep else None


def printed(name: str) -> str:
    """A name as a line prints it: a character that is not printable as its escape
    (`\\n`), so no name breaks its line."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in name)


def shown(d: str) -> str:
    """A root's directory as every line prints it: `./` for the repository root."""
    return "./" if d == "." else printed(d)


def _tail(text: str, keep: int) -> str:
    """`text`, or its last `keep` characters behind `…` when it is longer: a path, a
    message and a coordinate say the most at their end."""
    return text if len(text) <= keep else "…" + text[-keep:]


def by_dir(roots: Iterable[Root]) -> dict[str, Root]:
    return {root.dir: root for root in roots}


def is_maven_file(path: str) -> bool:
    """Whether Maven reads `path` from where it lies: a pom, which a module outside its
    directory can name as its parent by `<relativePath>`; a wrapper, which scip-java runs
    in the directory it builds; a file under a `.mvn/` directory, which the launcher finds
    by walking up from that directory."""
    d, _, base = path.rpartition("/")
    return base in ("pom.xml", "mvnw") or ".mvn" in d.split("/")


def is_build_file(root: Root, path: str) -> bool:
    """Whether a change to `path`, which `root` owns, can change what its build compiles:
    for Maven a Maven file (`is_maven_file`); for Gradle a build script, a
    gradle.properties, the wrapper, or a file under `gradle/`, `buildSrc/` or a build the
    settings file includes; for sbt an `.sbt` file anywhere under the root, or a file
    right under its project/ directory, the meta-build (build.properties, plugins, build
    code)."""
    if root.tool == "maven":
        return is_maven_file(path)
    rel = relative(root.dir, path)
    if root.tool == "sbt":
        return rel.endswith(".sbt") or (rel.startswith("project/") and rel.count("/") == 1)
    base = rel.rpartition("/")[2]
    return (
        base.endswith((".gradle", ".gradle.kts"))
        or base == "gradle.properties"
        or rel == "gradlew"
        or rel.startswith(("gradle/", "buildSrc/", *(f"{d}/" for d in root.included)))
    )


def indexes(root: Root, path: str) -> bool:
    """Whether the build of `root`, a root that builds, can write a document for the
    source at `path`: for Gradle what `gradle_compiles` names, for sbt what `sbt_compiles`
    names; for Maven Java or Scala outside `src/<set>/resources/`, as `reactor_langs`
    counts them, since scip-java reads no Kotlin under Maven and Maven copies resources
    uncompiled."""
    if root.tool == "gradle":
        return gradle_compiles(root, path)
    if root.tool == "sbt":
        return sbt_compiles(root, path)
    return not is_kotlin(path) and not is_resource(path)


def expand(
    roots: Mapping[str, Root], paths: Sequence[str], changed: Sequence[str], deleted: Sequence[str]
) -> tuple[list[str], list[str]]:
    """The window's sources, (changed, deleted), each sorted and unique; `roots` and
    `paths` are at the window's head. A changed or deleted build file re-reads every source
    of its root, and so does a root file of any tool in the root's own directory: it can
    change the root's tool (a pom.xml deleted beside a build.gradle) or make the root the
    owner of sources another root built (a build.gradle added above a Maven root). A
    changed or deleted pom.xml anywhere, which a module of any root can name as its parent
    by `<relativePath>`, and a `mvnw` or `.mvn/` file under no root, which the launcher
    finds by walking up from the directory it builds in, re-read every Maven root that
    builds: only their poms tell which of them read it. A deleted root file that no root
    at the head holds took its build away: every source under its directory is re-read,
    so a root below it now builds its own sources from the new top. A source no building
    root owns, or that its root's build does not index (`indexes`: Kotlin under Maven,
    Scala under Gradle, resources, Gradle's build logic), retires without a build, so a
    window that changes only such sources builds no root."""
    gone_files = set(deleted)
    out_changed = {p for p in changed if is_source(p)}
    out_deleted = {p for p in deleted if is_source(p)}
    rebuilt: set[str] = set()  # the dirs of the roots a build file re-reads
    gone: set[str] = set()  # the dirs whose build went away
    every_maven = False  # a pom, or a Maven file under no root, changed
    for path in (*changed, *deleted):
        d, _, base = path.rpartition("/")
        root = owner(roots, path)
        if base == "pom.xml" or (root is None and is_maven_file(path)):
            every_maven = True
        if root is not None and (
            is_build_file(root, path) or (base in ROOT_FILE_TOOL and (d or ".") == root.dir)
        ):
            rebuilt.add(root.dir)
        elif root is None and path in gone_files and base in ROOT_FILE_TOOL:
            gone.add(d or ".")
    if every_maven:
        rebuilt.update(r.dir for r in roots.values() if r.tool == "maven" and not r.skip)
    if rebuilt or gone:
        for path in filter(is_source, paths):
            root = owner(roots, path)
            if (root is not None and root.dir in rebuilt) or _under(path, gone):
                out_changed.add(path)
    for path in out_changed:
        root = owner(roots, path)
        if root is None or root.skip or not indexes(root, path):
            out_deleted.add(path)
    return sorted(out_changed - out_deleted, key=_bytes), sorted(out_deleted, key=_bytes)


def sources(paths: Iterable[str]) -> list[str]:
    """Every tracked source, a full run's change list: the harness retires each one no
    build documents, under a skipped root or under none."""
    return sorted((p for p in paths if is_source(p)), key=_bytes)


def modules(
    roots: Mapping[str, Root], paths: Iterable[str], only: frozenset[str] | None = None
) -> list[str]:
    """The directories of the pom.xml files under a maven root that builds, and is in
    `only` when given (the dirs of the roots a pass built), sorted by bytes; a directory
    with a `src` segment is left out."""
    dirs: set[str] = set()
    for path in paths:
        d, _, base = path.rpartition("/")
        if base != "pom.xml" or "src" in d.split("/"):
            continue
        root = owner(roots, path)
        if (
            root is not None
            and root.tool == "maven"
            and not root.skip
            and (only is None or root.dir in only)
        ):
            dirs.add(d or ".")
    return sorted(dirs, key=_bytes)


def touched(roots: Mapping[str, Root], names: Iterable[str]) -> list[Root]:
    """The roots that build and own a path of `names`, sorted by dir: those a window's
    changed sources touch, or in a full run every root that owns a source."""
    hit = {
        root.dir: root
        for name in names
        if (root := owner(roots, name)) is not None and not root.skip
    }
    return [hit[d] for d in sorted(hit, key=_bytes)]


def _count(n: int, one: str, many: str) -> str:
    return f"1 {one}" if n == 1 else f"{n} {many}"


def note_line(roots: Mapping[str, Root], paths: Iterable[str]) -> str:
    """The one summary line of what no build covers, or "": the nothing-built line when
    no root that builds owns a source, the left-out line when one does. Its entries are
    the skipped roots that own a source, in dir order, the sources under no root, and
    the Kotlin sources outside resources of each Maven root that builds, by root in dir
    order, each name cut to its end. They fit in NOTE_CHARS: Kotlin entries, then roots
    past the first, are counted instead of named, from the last, until they do, and no
    entry is cut in its middle."""
    built, skipped, homeless, kotlin = False, set[str](), list[str](), dict[str, int]()
    for path in sources(paths):
        root = owner(roots, path)
        if root is None:
            homeless.append(path)
        elif root.skip:
            skipped.add(root.dir)
        else:
            built = True
            if root.tool == "maven" and is_kotlin(path) and not is_resource(path):
                kotlin[root.dir] = kotlin.get(root.dir, 0) + 1
    named = [
        f"{_tail(shown(d), SHOWN_CHARS)} ({roots[d].tool}: {roots[d].skip})"
        for d in sorted(skipped, key=_bytes)
    ]
    tail = []
    if homeless:
        above = "it" if len(homeless) == 1 else "them"
        first = _tail(printed(homeless[0]), SHOWN_CHARS)
        tail.append(
            f"{_count(len(homeless), 'source', 'sources')} in no build root (no pom.xml, "
            f"Gradle or sbt build file above {above}; first: {first})"
        )
    unindexed = [
        f"{_count(kotlin[d], 'Kotlin source', 'Kotlin sources')} under the Maven root "
        f"{_tail(shown(d), SHOWN_CHARS)}; Kotlin under Maven is not indexed"
        for d in sorted(kotlin, key=_bytes)
    ]
    if not named and not tail and not unindexed:
        return ""

    def entries(n: int, k: int) -> str:  # the first n roots and k Kotlin roots named
        more, more_kotlin = len(named) - n, len(unindexed) - k
        counted = [f"and {_count(more, 'more root', 'more roots')}"] if more else []
        counted_kotlin: list[str] = []
        if more_kotlin and k:
            maven = _count(more_kotlin, "more Maven root", "more Maven roots")
            counted_kotlin = [f"and {maven} with Kotlin"]
        elif more_kotlin:  # none named, so none is "more"
            maven = _count(more_kotlin, "Maven root", "Maven roots")
            counted_kotlin = [f"{maven} with Kotlin, which Maven does not index"]
        return "; ".join(named[:n] + counted + tail + unindexed[:k] + counted_kotlin)

    n, k = min(len(named), NAMED_ROOTS), min(len(unindexed), NAMED_ROOTS)
    while k > 0 and len(entries(n, k)) > NOTE_CHARS:
        k -= 1
    while n > 1 and len(entries(n, k)) > NOTE_CHARS:
        n -= 1
    return (LEFT_OUT if built else NOTHING_BUILT) + entries(n, k)


def root_lines(roots: Sequence[Root], paths: Sequence[str]) -> Iterator[str]:
    """What `roots` prints: a line per skipped root and per other tool's root file in a
    root's directory, in dir order, then the note line when one applies."""
    tracked = set(paths)
    for root in roots:
        skipped = f">> jvm root skipped: {shown(root.dir)}"
        if root.skip:
            yield f"{skipped} ({root.tool}: {root.skip})"
        prefix = "" if root.dir == "." else root.dir + "/"
        for tool in TOOLS:
            if tool != root.tool and any(prefix + name in tracked for name in ROOT_FILES[tool]):
                yield f"{skipped} ({tool}: {root.tool} takes this directory)"
    if line := note_line(by_dir(roots), paths):
        yield line


# --- a failed root's fixed line (`failure`) -------------------------------------------

# The fixed lines' markers, which the worker's record reads (tier_health._JVM_MARKER).
BUILD_FAILED = ">> jvm build failed: "
UNAVAILABLE = ">> jvm dependencies unavailable: "
# not a setting: the last fixed line and the closing line after it stay inside the 600
# characters of output a tier-health record keeps
LINE_CHARS = 450
# not a setting: a sibling's why, whose coordinate a long groupId can stretch
WHY_CHARS = 120
# not a setting: a longer log line reads as several, so no line a build prints holds
# the harness's memory
LOG_LINE_BYTES = 1 << 16
# The why of a root whose build the sandbox's CPU or memory limit ended.
EXIT_WHYS: dict[int, str] = {
    152: "exit 152: a process used its CPU time limit, LOOM_CODE_SANDBOX_CPU_SECONDS",
    137: "exit 137: killed, often out of memory; LOOM_CODE_SCIP_JVM_HEAP_MB, "
    "LOOM_CODE_SANDBOX_MEMORY_MB",
}

# A JDK the build asks for that the tier does not have, in Maven's, Gradle's and javac's
# words. Gradle puts its host's OS between "machine" and "matching", and capitalizes the
# download sentence that follows.
TOOLCHAIN_RE = re.compile(
    r"No matching toolchains found|Cannot find a Java installation on your machine"
    r"|No locally installed toolchains match"
    r"|(?i:toolchain download repositories have not been configured)|No toolchain found"
    r"|Cannot find matching toolchain definitions|release version \d+ not supported"
    r"|invalid target release|invalid source release"
    r"|(?:Source|Target) option \d+ is no longer supported"
)
# A dependency or plugin that could not be downloaded, in Maven's, Gradle's and sbt's words.
DEPENDENCY_RE = re.compile(
    r"Could not resolve dependencies|Could not transfer artifact|Could not find artifact"
    r"|Failure to find |Non-resolvable parent POM|Unresolveable build extension"
    r"|Plugin .* or one of its dependencies could not be resolved"
    r"|Could not resolve all (?:files|dependencies|artifacts)|Could not GET '|Could not download "
    r"|Plugin \[id: '[^']*'.*\] was not found|sbt\.librarymanagement\.ResolveException"
    r"|unresolved dependency:|Error downloading "
)

SEMANTICDB_WHY = "semanticdb-scalac has no release for this Scala version"
KILLED_WHY = "a JVM the build started was killed"
SIBLING_WHY = "is built in this repository, not by this root's default build"
# The whys a log line's own words give, in the order a log is judged: the first one any
# line holds is the build's, with an artifact the repository builds right after
# semanticdb-scalac (`_verdict`). semanticdb-scalac before a download: no registry has a
# plugin scalameta never published. Threads before the heap: the JVM words a thread it
# could not start as an OutOfMemoryError. Every class with words of its own before a
# killed JVM: Maven's javac wrapper also comes around javac's own words.
_WORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        SEMANTICDB_WHY,
        re.compile(
            r"^(?=.*semanticdb-scalac)(?=.*(?:not found|Could not find artifact|Failure to find))"
        ),
    ),
    ("a thread could not start", re.compile(r"unable to create native thread")),
    (
        "a JVM could not reserve its memory",
        re.compile(
            r"There is insufficient memory for the Java Runtime Environment"
            r"|Could not reserve enough space for"
        ),
    ),
    ("a JVM ran out of heap", re.compile(r"OutOfMemoryError")),
    ("the build asks for a JDK the tier does not have", TOOLCHAIN_RE),
    (
        KILLED_WHY,
        re.compile(r"disappeared unexpectedly|finished with non-zero exit value (?:137|152)\b"),
    ),
)
# What Maven prints around a forked javac's output it cannot parse; with nothing after it
# but blank lines and Maven's trailer, a javac a limit killed.
JAVAC_WRAPPER = "Failure executing javac, but could not parse the error:"
# A Maven log line of a level other than ERROR: it ends what a javac wrapper wraps.
_MAVEN_LEVEL = re.compile(r"\[(?:INFO|WARNING|WARN|DEBUG)\]")
# Maven's trailer, after the cause in its summary, and sbt's: neither says why.
_MAVEN_TRAILER = re.compile(
    r"\[ERROR\]\s*$|\[ERROR\] (?:-> \[Help|\[Help |To see the full stack trace"
    r"|Re-run Maven using|For more information about the errors|After correcting the problems)"
    r"|\[ERROR\]\s+mvn .* -rf\b"
)
_SBT_TRAILER = re.compile(
    r"\[error\]\s*$|\[error\] (?:Total time: |\([^)]*/ compileIncremental\) Compilation failed$"
    r"|\d+ errors? found$|one error found$)"
)
# An artifact Maven could not find, by groupId and artifactId; and Maven's list of them.
_COORD = re.compile(r"(?P<g>[\w.-]+):(?P<a>[\w.-]+):[\w.-]+(?::[\w.-]+)*")
_MISSING = re.compile(rf"(?:Could not find artifact|Failure to find) {_COORD.pattern}")
_UNRESOLVED = re.compile(r"The following artifacts could not be resolved: (.*)")
_HELP = re.compile(r" -> \[Help \d+\]$")


class _Log(NamedTuple):
    """What `failure` keeps of a root's log, read once: no more lines than its rules use."""

    first: dict[str, str]  # each why a line's own words give, with the first such line
    missing: list[tuple[str, str]]  # the artifacts Maven could not find, in order
    dependency: bool  # a line names a download that failed
    own_project: bool  # a Gradle line names a project of the build itself
    compiler_error: str  # the first line a compiler wrote an error on
    wrong: list[str] | None  # the lines under Gradle's "What went wrong"; None: no heading
    maven: list[str]  # the first lines of the last [ERROR] run with one past its trailer
    sbt: str  # the first line that is no trailer, of the last [error] run that has one
    last: str  # the last line that is not blank


def _scan(lines: Iterable[str]) -> _Log:
    """`lines`, a root's whole log, read once into what `failure`'s rules read."""
    first: dict[str, str] = {}
    missing: dict[tuple[str, str], None] = {}
    dependency = own_project = False
    wrapper = compiler_error = sbt = last = ""
    wrong: list[str] | None = None
    maven: list[str] = []
    maven_run: list[str] | None = None
    sbt_run: str | None = None
    for raw in lines:
        line = raw.rstrip("\r\n")
        blank = not line.strip()
        last = last if blank else line
        if wrapper and _MAVEN_LEVEL.match(line):
            first.setdefault(KILLED_WHY, wrapper)  # it wrapped nothing
            wrapper = ""
        elif wrapper and not blank and not _MAVEN_TRAILER.match(line):
            wrapper = ""  # javac's own words follow it
        if JAVAC_WRAPPER in line:
            wrapper = line
        for why, pattern in _WORDS:
            if why not in first and pattern.search(line):
                first[why] = line
        for found in _MISSING.finditer(line):
            missing.setdefault((found["g"], found["a"]))
        if (listed := _UNRESOLVED.search(line)) is not None:
            # the list ends where its explanation starts; a coordinate holds no ": "
            for found in _COORD.finditer(listed[1].split(": ", 1)[0]):
                missing.setdefault((found["g"], found["a"]))
        dependency = dependency or DEPENDENCY_RE.search(line) is not None
        own_project = own_project or "Could not resolve project :" in line
        if not compiler_error and (line.startswith("e: ") or ": error: " in line):
            compiler_error = line
        if wrong is None and line.strip() == "* What went wrong:":
            wrong = []
        elif wrong is not None and len(wrong) < 2 and (wrong or not blank):
            wrong.append(line)  # the first line under it that is not blank, and the next
        if line.startswith("[ERROR]"):
            if maven_run is None:
                maven_run = []
            if len(maven_run) < 3 and not _MAVEN_TRAILER.match(line):
                maven_run.append(line)
        elif maven_run is not None:
            # a run of trailer lines alone (Maven's -e puts a stack trace between the
            # summary and its trailer) keeps the run before it
            maven, maven_run = maven_run or maven, None
        if line.startswith("[error]"):
            sbt_run = sbt_run or ("" if _SBT_TRAILER.match(line) else line)
        elif sbt_run is not None:
            sbt, sbt_run = sbt_run or sbt, None
    if wrapper:
        first.setdefault(KILLED_WHY, wrapper)
    return _Log(
        first,
        list(missing),
        dependency,
        own_project,
        compiler_error,
        wrong,
        maven_run or maven,
        sbt_run or sbt,
        last,
    )


def _cause(log: _Log) -> str:
    """The line that says why by its tool's rule: Gradle's first compiler error, else the
    line under its "What went wrong" heading (the one under "Execution failed for task"
    when it starts with `> `); Maven's last run of [ERROR] lines with a line past its
    trailer, read through "Compilation failure" and the javac wrapper to the compiler's
    own words; sbt's last run of [error] lines with a line past its trailer; else the
    log's last line."""
    if log.wrong is not None and (log.compiler_error or log.wrong):
        if log.compiler_error:
            return log.compiler_error
        head, below = log.wrong[0], log.wrong[1:]
        if head.startswith("Execution failed for task") and below and below[0].startswith("> "):
            return below[0][2:]
        return head
    if log.maven:
        at = 0
        if log.maven[0].rstrip().removesuffix(":").endswith("Compilation failure"):
            at = min(1, len(log.maven) - 1)
            if JAVAC_WRAPPER in log.maven[at]:
                at = min(2, len(log.maven) - 1)
        return log.maven[at]
    return log.sbt or log.last


def declared_artifacts(
    paths: Iterable[str], read: Callable[[str], str | None]
) -> set[tuple[str, str]]:
    """(groupId, artifactId) of each tracked pom.xml at the commit, the groupId its
    parent's when it has none of its own; a pom that does not parse declares nothing."""
    out: set[tuple[str, str]] = set()
    for path in paths:
        if path.rpartition("/")[2] != "pom.xml":
            continue
        text = read(path)
        try:
            project = ET.fromstring(text) if text is not None else None
        except ET.ParseError:
            project = None
        if project is None:
            continue
        artifact = (project.findtext("{*}artifactId") or "").strip()
        group = (
            project.findtext("{*}groupId") or project.findtext("{*}parent/{*}groupId") or ""
        ).strip()
        if group and artifact:
            out.add((group, artifact))
    return out


def _sibling(log: _Log, declared: Callable[[], Container[tuple[str, str]]]) -> str:
    """The why of a log whose missing artifact a tracked pom declares, at most WHY_CHARS
    characters; '' when there is none. Such an artifact is built in this repository, by a
    build other than the root's default one, which no registry fixes. The repository's
    poms are read only for an artifact Maven missed."""
    if not log.missing:
        return ""
    have = declared()
    built = next((f"{g}:{a}" for g, a in log.missing if (g, a) in have), "")
    if not built:
        return ""
    why = f"{built} {SIBLING_WHY}"
    return why if len(why) <= WHY_CHARS else _tail(why, WHY_CHARS - 1)


def _verdict(log: _Log, declared: Callable[[], Container[tuple[str, str]]]) -> tuple[str, str, str]:
    """(marker, why, the line that says why) of a failed root's log, by the first class it
    holds: semanticdb-scalac with no release, an artifact this repository builds outside
    the root's default build, then each other class `_WORDS` names, in its order; else a
    download that failed (one of the build's own Gradle projects aside); else the build."""
    if SEMANTICDB_WHY in log.first:
        return BUILD_FAILED, SEMANTICDB_WHY, log.first[SEMANTICDB_WHY]
    if sibling := _sibling(log, declared):
        return BUILD_FAILED, sibling, _cause(log)
    for why, _ in _WORDS:  # semanticdb-scalac's is not in `log.first` here
        if why in log.first:
            return BUILD_FAILED, why, log.first[why]
    if log.dependency and not log.own_project:
        return UNAVAILABLE, "", _cause(log)
    return BUILD_FAILED, "", _cause(log)


def _clean(line: str, trees: Sequence[str]) -> str:
    """`line` as a fixed line carries it: the tree's path dropped wherever it occurs, so
    a path reads from the repository root and never names the host's checkout; Maven's
    `-> [Help n]` dropped from its end; each run of whitespace one space; each character
    that is not printable escaped."""
    for tree in trees:
        line = line.replace(f"file://{tree}/", "").replace(f"{tree}/", "")
    return printed(_HELP.sub("", " ".join(line.split())))


def fixed_line(
    d: str,
    rc: int,
    why: str,
    lines: Iterable[str],
    trees: Sequence[str],
    declared: Callable[[], Container[tuple[str, str]]],
) -> str:
    """The fixed line of the root at `d`, whose build exited `rc`: a sandbox limit's
    exit, or the `why` the harness recorded, names the why alone; otherwise the root's
    whole log (`lines`) gives the marker, the why and the cause, with the paths under
    `trees` (the tree's path, longest spelling first) dropped from it. At most
    LINE_CHARS characters: a long directory and a long cause keep their ends."""
    if rc in EXIT_WHYS or why:
        marker, why, cause = BUILD_FAILED, EXIT_WHYS.get(rc, why), ""
    else:
        marker, why, cause = _verdict(_scan(lines), declared)
        cause = _clean(cause, trees)
    head = f"{marker}{_tail(shown(d), SHOWN_CHARS)}" + (f" ({why})" if why else "")
    room = LINE_CHARS - len(head) - len(": ")
    if not cause:
        return head
    return f"{head}: {cause if len(cause) <= room else _tail(cause, room - 1)}"


def _read_fields(file: str) -> list[str]:
    """Every NUL-separated field of `file`, empty ones too: a list's last field, after
    its closing NUL, is empty."""
    try:
        with open(file, "rb") as f:
            data = f.read()
    except OSError as e:
        raise ListError(f"cannot read {file}: {e.strerror}") from e
    return [name.decode("utf-8", "surrogateescape") for name in data.split(b"\0")]


def _read_list(file: str) -> list[str]:
    return [name for name in _read_fields(file) if name]


def _write_list(file: str, names: Iterable[str]) -> None:
    try:
        with open(file, "wb") as f:
            f.write(b"".join(_bytes(name) + b"\0" for name in names))
    except OSError as e:
        raise ListError(f"cannot write {file}: {e.strerror}") from e


def _keeps(args: argparse.Namespace) -> Callable[[str], bool]:
    """Whether a path stays: every path but a source the `--kept` list lacks."""
    if args.kept is None:
        return lambda _: True
    kept = frozenset(_read_list(args.kept))
    return lambda path: path in kept or not is_source(path)


def _tracked(args: argparse.Namespace) -> list[str]:
    return list(filter(_keeps(args), _read_list(args.paths)))


def _read_roots(file: str) -> dict[str, Root]:
    """`roots`'s records: `tool\\0dir\\0status\\0included\\0`, status `build` or
    `skip:<reason>`, included a Gradle root's included builds joined with `\\n`, empty
    for every other root (so read with its empty fields)."""
    fields = _read_fields(file)
    if fields.pop() or len(fields) % 4:  # every record ends in a NUL
        raise ListError(f"{file}: not a list of roots")
    roots = []
    for tool, d, status, included in zip(*(fields[i::4] for i in range(4)), strict=True):
        if tool not in TOOLS or (status != "build" and not status.startswith("skip:")):
            raise ListError(f"{file}: not a list of roots")
        skip = status.removeprefix("skip:") if status != "build" else ""
        roots.append(Root(tool, d, skip, tuple(filter(None, included.split("\n")))))
    return by_dir(roots)


def _roots(args: argparse.Namespace) -> None:
    paths = _tracked(args)
    with CommitReader(args.repo, args.commit) as reader:
        roots = find_roots(paths, reader.read, missing_tools(args.missing))
    records = (
        (
            root.tool,
            root.dir,
            f"skip:{root.skip}" if root.skip else "build",
            "\n".join(root.included),
        )
        for root in roots
    )
    _write_list(args.out, (field for record in records for field in record))
    for line in root_lines(roots, paths):
        print(line)


def _expand(args: argparse.Namespace) -> None:
    keeps = _keeps(args)
    paths, changed = (list(filter(keeps, _read_list(f))) for f in (args.paths, args.changed))
    out_changed, out_deleted = expand(
        _read_roots(args.roots), paths, changed, _read_list(args.deleted)
    )
    _write_list(args.changed, out_changed)
    _write_list(args.deleted, out_deleted)


def _sources(args: argparse.Namespace) -> None:
    _write_list(args.out, sources(_tracked(args)))


def _read_built(file: str) -> frozenset[str]:
    """`touched`'s records, `tool\\0dir\\0`: the dirs of the roots a pass built."""
    fields = _read_list(file)
    if len(fields) % 2 or any(tool not in TOOLS for tool in fields[::2]):
        raise ListError(f"{file}: not a list of built roots")
    return frozenset(fields[1::2])


def _modules(args: argparse.Namespace) -> None:
    only = _read_built(args.only) if args.only is not None else None
    _write_list(args.out, modules(_read_roots(args.roots), _tracked(args), only))


def _touched(args: argparse.Namespace) -> None:
    built = touched(_read_roots(args.roots), _read_list(args.list))
    _write_list(args.out, (field for root in built for field in (root.tool, root.dir)))


def _langs(args: argparse.Namespace) -> None:
    # the root's own paths, as find_roots gives maven_skip
    own = [path for path in _tracked(args) if _under(path, (args.root,))]
    with CommitReader(args.repo, args.commit) as reader:
        langs = reactor_langs(Root("maven", args.root, ""), own, reader.read)
    if langs:
        print(" ".join(sorted(langs)))


def _shown(args: argparse.Namespace) -> None:
    """Each directory of the list as a line prints it, one a line, in the list's order."""
    for d in _read_list(args.list):
        print(shown(d))


def _failure(args: argparse.Namespace) -> None:
    # the tree as the harness names it and as a JVM does (its working directory, links
    # resolved), the longer first so neither leaves part of the other
    trees = sorted(
        {args.tree.rstrip("/"), os.path.realpath(args.tree)} - {"", "/"}, key=len, reverse=True
    )
    try:
        log = open(args.log, "rb")
    except OSError as e:
        raise ListError(f"cannot read {args.log}: {e.strerror}") from e
    with log, CommitReader(args.repo, args.commit) as reader:
        lines = (
            raw.decode("utf-8", "replace")
            for raw in iter(lambda: log.readline(LOG_LINE_BYTES), b"")
        )
        print(
            fixed_line(
                args.dir,
                args.rc,
                args.why,
                lines,
                trees,
                lambda: declared_artifacts(_tracked(args), reader.read),
            )
        )


def _gradle_jvmargs(args: argparse.Namespace) -> None:
    """The `org.gradle.jvmargs` value of the gradle.properties of the root at `--dir`,
    as the file writes it at the commit (`property_value`), its bytes as committed: the
    harness writes it into the Gradle user home's own file, which wins over the root's.
    Read from git, never the tree, which an earlier build of the pass may have changed;
    nothing for a file the commit lacks or holds above READ_LIMIT, or that sets no such
    key."""
    top = "" if args.dir == "." else args.dir + "/"
    with CommitReader(args.repo, args.commit) as reader:
        data = reader.read_bytes(f"{top}gradle.properties")
    # ISO-8859-1, as Java reads a properties file: each byte one character, written back
    value = property_value(data.decode("latin-1"), "org.gradle.jvmargs") if data else None
    if value:
        sys.stdout.buffer.write(value.encode("latin-1"))


def _parser() -> argparse.ArgumentParser:
    tracked = argparse.ArgumentParser(add_help=False)
    tracked.add_argument("--paths", required=True, help="every tracked path at the commit")
    tracked.add_argument("--kept", help="the tracked paths the entry keeps")
    parser = argparse.ArgumentParser(prog="jvm_roots", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("roots", parents=[tracked])
    command.add_argument("--repo", required=True)
    command.add_argument("--commit", required=True)
    command.add_argument("--out", required=True)
    command.add_argument(
        "--missing", default="", help="the build tools not on the job's PATH, comma-separated"
    )
    command.set_defaults(run=_roots)
    command = commands.add_parser("expand", parents=[tracked])
    command.add_argument("--roots", required=True)
    command.add_argument("--changed", required=True)
    command.add_argument("--deleted", required=True)
    command.set_defaults(run=_expand)
    command = commands.add_parser("sources", parents=[tracked])
    command.add_argument("--out", required=True)
    command.set_defaults(run=_sources)
    command = commands.add_parser("modules", parents=[tracked])
    command.add_argument("--roots", required=True)
    command.add_argument("--out", required=True)
    command.add_argument("--only", help="the roots a pass built, as `touched` writes them")
    command.set_defaults(run=_modules)
    command = commands.add_parser("touched")
    command.add_argument("--roots", required=True)
    command.add_argument("--list", required=True, help="the sources the pass builds for")
    command.add_argument("--out", required=True)
    command.set_defaults(run=_touched)
    command = commands.add_parser("langs", parents=[tracked])
    command.add_argument("--repo", required=True)
    command.add_argument("--commit", required=True)
    command.add_argument("--root", required=True, help="a maven root's dir, . for the top")
    command.set_defaults(run=_langs)
    command = commands.add_parser("shown")
    command.add_argument("--list", required=True, help="directories, NUL-separated")
    command.set_defaults(run=_shown)
    command = commands.add_parser("failure", parents=[tracked])
    command.add_argument("--repo", required=True)
    command.add_argument("--commit", required=True)
    command.add_argument("--log", required=True, help="the failed root's whole build log")
    command.add_argument("--dir", required=True, help="the root's dir, . for the top")
    command.add_argument("--tree", required=True, help="the tree the root built in")
    command.add_argument("--rc", type=int, default=1, help="the build's exit status")
    command.add_argument("--why", default="", help="the why the harness recorded, if any")
    command.set_defaults(run=_failure)
    command = commands.add_parser("gradle-jvmargs")
    command.add_argument("--repo", required=True, help="the repository to read the commit from")
    command.add_argument("--commit", required=True, help="the commit the pass indexes")
    command.add_argument("--dir", required=True, help="the Gradle root's directory")
    command.set_defaults(run=_gradle_jvmargs)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    # a name's printable characters print as UTF-8, whatever the locale's encoding
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    args = _parser().parse_args(argv)
    try:
        args.run(args)
    except ListError as e:
        print(f"jvm_roots: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
