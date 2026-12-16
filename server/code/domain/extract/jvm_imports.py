"""Where a Java, Kotlin or Scala import names a repository file: the source root a file
sits under, the JVM source roots beside it and, from a test source set, the main ones, and
the files an imported class may be in; and the files a type name a Java or Scala file does
not declare can come from (F1, `TypeOrigins`).

A Gradle, Maven or sbt source set keeps each language in its own directory
(`src/main/java`, `src/main/kotlin`, `src/main/scala`), and a test set (`src/test/...`)
compiles against the main set, so an import is tried under the importing file's own root,
the JVM roots beside it and, from a set other than `main`, the main roots. A class lives in
a file named after it in any of the three languages, the importing file's own first. A
Scala package's object (`package.scala`) holds members of the package beside its files: a
Scala import of a lower-case name tries it last, unless a directory of that name holds
files (a package, which no package object member may be named like), and a wildcard tries
the object file of what it opens, then the package object of the package it opens. The
platforms' own packages name no repository file.

A type name binds repository-wide only to a type declared in a file the name can come from:
the files its single-type import resolved to; for a name no import binds and no implicit
import gives, a file named after it in the file's own package or in a package or class the
file imports on demand. Java resolves a simple name to its own package ahead of every
on-demand import, and a public top-level type lives in a file of its name, so a library's
on-demand import never makes a repository class of another package the answer. Scala ranks
a wildcard import above the file's own package, so a Scala file with a wildcard not known
to open a repository package allows no file for a name it neither declares nor imports. A
name declared both in a wildcard's package and in a package in force, in two packages in
force, or in two packages it imports with wildcards, binds to neither: imports and
packaging blocks count for the whole file, so the index does not tell which one is in force
at a site. Nor does a name that a file other than a Python or TypeScript one also declares
outside the file's roots, in a directory named like one of those packages (another sbt
subproject's copy of the package). A file whose tree has a syntax error allows no file: each
rule proves that no import says otherwise, and error recovery can leave an import's tokens
outside every `import_declaration`.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from server.code.domain.extract.lane_units import ancestor_candidates, dotted_scope
from server.code.domain.extract.name_scope import LANGUAGE_EXTENSIONS

# The packages of the JVM platforms and their standard libraries: an import of one names
# no repository file
PLATFORM_PREFIXES: tuple[str, ...] = (
    "java.",
    "javax.",
    "jakarta.",
    "kotlin.",
    "kotlinx.",
    "scala.",
    "android.",
    "androidx.",
)
# The mark of a specifier tried under the file's directory and each ancestor: the class's
# full package path, for a file whose directories leave out the head of its package
ANY_ROOT = "?"
# The end of a Scala wildcard import's specifier (`a/b/*`): the package or object it opens
WILDCARD = "/*"
# The file of a Scala package's object, in the package's directory
_PACKAGE_OBJECT = "package.scala"
# The source directories of a Gradle, Maven or sbt source set
LANG_DIRS: tuple[str, ...] = ("java", "kotlin", "scala")
# sbt's directory of the sources of one Scala version (`scala-2.13`, `scala-3`), read as a
# `scala` directory
_VERSIONED_SCALA_DIR = re.compile(r"scala-\d[\w.]*")
# The files an import tries, its own language's first
EXTENSIONS: dict[str, tuple[str, ...]] = {
    "java": (".java", ".kt", ".scala"),
    "kotlin": (".kt", ".java", ".scala"),
    "scala": (".scala", ".java", ".kt"),
}
# The source set every other one (`test`, `testFixtures`, `integrationTest`) compiles against
_MAIN = "main"
# The origin of a Scala candidate in a directory outside every origin dotted like one of
# their packages (another sbt subproject's copy of the package)
_ELSEWHERE = -1
# The extensions of the files in such a directory that declare no type a Scala site names:
# Python's and the TypeScript family's, which the name gate also places by path
_PY_TS_EXTENSIONS = (*LANGUAGE_EXTENSIONS["python"], *LANGUAGE_EXTENSIONS["typescript"])
# The public top-level types of package java.lang in Java SE 21, which every Java file
# imports. Generated, not hand-picked: `jimage list` over the java.base module of a JDK 21
# for the `java/lang/<Name>.class` entries, then the types `javap -public` prints as public.
# Nested types are left out.
JAVA_LANG_TYPES: frozenset[str] = frozenset(
    "AbstractMethodError Appendable ArithmeticException ArrayIndexOutOfBoundsException "
    "ArrayStoreException AssertionError AutoCloseable Boolean BootstrapMethodError Byte "
    "Character CharSequence Class ClassCastException ClassCircularityError ClassFormatError "
    "ClassLoader ClassNotFoundException ClassValue Cloneable CloneNotSupportedException "
    "Comparable Deprecated Double Enum EnumConstantNotPresentException Error Exception "
    "ExceptionInInitializerError Float FunctionalInterface IllegalAccessError "
    "IllegalAccessException IllegalArgumentException IllegalCallerException "
    "IllegalMonitorStateException IllegalStateException IllegalThreadStateException "
    "IncompatibleClassChangeError IndexOutOfBoundsException InheritableThreadLocal "
    "InstantiationError InstantiationException Integer InternalError InterruptedException "
    "Iterable LayerInstantiationException LinkageError Long MatchException Math Module "
    "ModuleLayer NegativeArraySizeException NoClassDefFoundError NoSuchFieldError "
    "NoSuchFieldException NoSuchMethodError NoSuchMethodException NullPointerException Number "
    "NumberFormatException Object OutOfMemoryError Override Package Process ProcessBuilder "
    "ProcessHandle Readable Record ReflectiveOperationException Runnable Runtime "
    "RuntimeException RuntimePermission SafeVarargs ScopedValue SecurityException "
    "SecurityManager Short StackOverflowError StackTraceElement StackWalker StrictMath String "
    "StringBuffer StringBuilder StringIndexOutOfBoundsException StringTemplate "
    "SuppressWarnings System Thread ThreadDeath ThreadGroup ThreadLocal Throwable "
    "TypeNotPresentException UnknownError UnsatisfiedLinkError UnsupportedClassVersionError "
    "UnsupportedOperationException VerifyError VirtualMachineError Void "
    "WrongThreadException".split()
)
# The types every Scala file sees without an import, besides `java.lang`'s. Generated, not
# hand-picked: the class files at the top of package `scala` in scala-library 2.13.16 and
# scala3-library_3 3.3.9 without a `$` in their name, the `type` aliases of
# `scala/package.scala` and `scala/Predef.scala`, and the types the compiler defines with no
# class file (`Any`, `AnyKind`, `AnyRef`, `Matchable`, `Nothing`, `Null`, `Singleton`).
# Lower-case annotation classes (`deprecated`, `inline`) are left out: no type site is
# lower-case.
SCALA_DEFAULT_TYPES: frozenset[str] = frozenset(
    "AbstractMethodError Any AnyKind AnyRef AnyVal AnyValCompanion App Array "
    "ArrayIndexOutOfBoundsException BigDecimal BigInt Boolean BufferedIterator Byte CanEqual "
    "CanThrow Char Class ClassCastException Cloneable Console Conversion DelayedInit Double "
    "DummyImplicit Dynamic Either EmptyTuple Enumeration Equals Equiv Error Exception Float "
    "Fractional Function Function0 Function1 Function10 Function11 Function12 Function13 "
    "Function14 Function15 Function16 Function17 Function18 Function19 Function2 Function20 "
    "Function21 Function22 Function3 Function4 Function5 Function6 Function7 Function8 "
    "Function9 IArray IllegalArgumentException IndexOutOfBoundsException IndexedSeq Int "
    "Integral InterruptedException Iterable IterableOnce Iterator LazyList Left List Long "
    "LowPriorityImplicits LowPriorityImplicits2 Manifest Map MatchError Matchable "
    "NoSuchElementException NonEmptyTuple None NotImplementedError Nothing Null "
    "NullPointerException NumberFormatException Numeric OptManifest Option Ordered Ordering "
    "PartialFunction PartialOrdering PartiallyOrdered PolyFunction Predef Product Product1 "
    "Product10 Product11 Product12 Product13 Product14 Product15 Product16 Product17 "
    "Product18 Product19 Product2 Product20 Product21 Product22 Product3 Product4 Product5 "
    "Product6 Product7 Product8 Product9 Proxy Range Right RuntimeException "
    "ScalaReflectionException Selectable Seq SerialVersionUID Serializable Set Short "
    "Singleton Some Specializable Stream String StringBuilder StringContext "
    "StringIndexOutOfBoundsException Symbol Throwable Traversable TraversableOnce Tuple "
    "Tuple1 Tuple10 Tuple11 Tuple12 Tuple13 Tuple14 Tuple15 Tuple16 Tuple17 Tuple18 Tuple19 "
    "Tuple2 Tuple20 Tuple21 Tuple22 Tuple3 Tuple4 Tuple5 Tuple6 Tuple7 Tuple8 Tuple9 "
    "UninitializedError UninitializedFieldError UniquenessCache Unit "
    "UnsupportedOperationException ValueOf Vector".split()
)
# The types a file of each language imports without naming them
IMPLICIT_TYPES: dict[str, frozenset[str]] = {
    "java": JAVA_LANG_TYPES,
    "scala": JAVA_LANG_TYPES | SCALA_DEFAULT_TYPES,
}


def is_platform(dotted: str) -> bool:
    """Whether a dotted package or class name is the platforms' own (`java.util.List`)."""
    return dotted.startswith(PLATFORM_PREFIXES)


def source_root(path: str, package: str) -> tuple[str, str]:
    """(root, left out): the directory before the longest tail of the file's package its
    directories end in, '' for the repository root, and the package's head that tail
    leaves, '' when the directories hold the whole package. Kotlin's layout for a pure
    Kotlin project leaves the common root package out: `src/main/kotlin/model/Item.kt` in
    `com.acme.model` → (`src/main/kotlin`, `com.acme`)."""
    dirs = path.split("/")[:-1]
    parts = package.split(".") if package else []
    tail = next(  # a tail of no segments always matches
        k
        for k in range(min(len(dirs), len(parts)), -1, -1)
        if dirs[len(dirs) - k :] == parts[len(parts) - k :]
    )
    return "/".join(dirs[: len(dirs) - tail]), ".".join(parts[: len(parts) - tail])


def roots(root: str) -> list[str]:
    """The source roots an import from under `root` is tried in, in order: `root` itself
    ('' is the repository root); for a root that is a JVM language directory, the other
    two beside it, and the `scala` one beside sbt's versioned `scala-2.13`; and for one of a
    source set other than `main` (`src/test/java`), the three main roots (`src/main/java`,
    `src/main/kotlin`, `src/main/scala`)."""
    parts = root.split("/")
    if parts[-1] not in LANG_DIRS and not _VERSIONED_SCALA_DIR.fullmatch(parts[-1]):
        return [root]
    heads = ["/".join(parts[:-1])]
    if len(parts) >= 3 and parts[-3] == "src" and parts[-2] != _MAIN:
        heads.append("/".join([*parts[:-2], _MAIN]))
    out = dict.fromkeys([root])
    for head in heads:
        out.update(dict.fromkeys(f"{head}/{d}" if head else d for d in LANG_DIRS))
    return list(out)


def _under(rs: list[str], stem: str) -> list[str]:
    return [f"{r}/{stem}" if r else stem for r in rs]


def import_specs(path: str, package: str, dotted: str) -> list[str]:
    """The include specifiers of the class `dotted` names, imported by the file at `path`
    in `package`: the class's path stem under each of `roots`. When the file's directories
    leave out its package's head, an import under that head drops it from the stem, and
    the full stem follows, marked for the ancestor ladder, for a class whose file keeps its
    whole package path."""
    stem = dotted.replace(".", "/")
    root, left_out = source_root(path, package)
    if not left_out:
        return _under(roots(root), stem)
    specs: list[str] = []
    if dotted.startswith(head := f"{left_out}."):
        specs = _under(roots(root), dotted[len(head) :].replace(".", "/"))
    return [*specs, f"{ANY_ROOT}{stem}"]


def candidates(from_path: str, spec: str, lang: str) -> list[str]:
    """The repository paths a specifier may name, in the extensions of `lang`'s order: the
    class's own file, then the file of the name before it when that name starts upper-case
    (a nested class, a member of an object; a lower-case name is a package, never a file);
    for a `?` specifier, the class's file under the importing file's directory, each
    ancestor and the root, nearest first. A Scala wildcard (`<stem>/*`) names the files of
    its stem, then the package object in the stem's directory. A Scala name that starts
    lower-case (a function, a value) may be a member of its package's object, tried last;
    an upper-case one is not: any file of the package may declare a class, trait or object,
    so for most the package object would be the wrong file."""
    exts = EXTENSIONS[lang]
    stem = spec.removesuffix(WILDCARD)
    opens = stem != spec
    if stem.startswith(ANY_ROOT):
        stem = stem[len(ANY_ROOT) :]
        found = [c for ext in exts for c in ancestor_candidates(from_path, stem + ext)]
        if opens:
            found += ancestor_candidates(from_path, f"{stem}/{_PACKAGE_OBJECT}")
        return found
    parent, _, name = stem.rpartition("/")
    stems = (stem, parent) if parent.rpartition("/")[2][:1].isupper() else (stem,)
    found = [f"{s}{ext}" for s in stems for ext in exts]
    if opens:
        found.append(f"{stem}/{_PACKAGE_OBJECT}")
    elif lang == "scala" and parent and not name[:1].isupper():
        found.append(f"{parent}/{_PACKAGE_OBJECT}")
    return found


def wanted_paths(from_path: str, specs: list[str], lang: str) -> list[str]:
    """Every repository path the imports may name, for one membership read."""
    out: dict[str, None] = {}
    for spec in specs:
        out.update(dict.fromkeys(candidates(from_path, spec, lang)))
    return list(out)


def resolve_imports(from_path: str, specs: list[str], present: set[str], lang: str) -> list[str]:
    """The indexed files the imports name: per specifier, the first of its candidates
    `present` holds, unless that is the importing file itself or a Scala package object
    the name rules out (`_package_specs`); a class of a library resolves to nothing."""
    hits: dict[str, str] = {}
    for spec in specs:
        hit = next((c for c in candidates(from_path, spec, lang) if c in present), None)
        if hit and hit != from_path:
            hits[spec] = hit
    ruled_out = _package_specs(specs, hits, present) if lang == "scala" else set()
    return list(dict.fromkeys(hit for spec, hit in hits.items() if spec not in ruled_out))


def _package_specs(specs: list[str], hits: Mapping[str, str], present: Collection[str]) -> set[str]:
    """The Scala specifiers imported by name whose hit is their package's object but whose
    name is a package: a directory `<segment>/<name>/` holds an indexed file anywhere in the
    live set, another sbt subproject included, `<segment>/<name>` being the last two
    segments of any of the file's specifiers that ends in the name. Scala lets no package
    object declare a member named like a package, so the include would be the wrong file.
    One pass over the live set, and none without such a hit."""
    by_name: dict[str, str] = {}
    for spec, hit in hits.items():
        parent, _, name = spec.rpartition("/")
        if not spec.endswith(WILDCARD) and hit == f"{parent}/{_PACKAGE_OBJECT}":
            by_name[spec] = name
    if not by_name:
        return set()
    names = set(by_name.values())
    dirs: dict[str, str] = {}
    for spec in specs:
        tail = spec.removesuffix(WILDCARD).removeprefix(ANY_ROOT).split("/")[-2:]
        if tail[-1] in names:
            dirs[f"/{'/'.join(tail)}/"] = tail[-1]
    # every path `/`-led, so a directory matches at a path's start as inside it
    listing = "/" + "\n/".join(present)
    packages = {name for d, name in dirs.items() if d in listing}
    return {spec for spec, name in by_name.items() if name in packages}


def _spec_dirs(from_path: str, spec: str) -> list[str]:
    """The directories a specifier of a package or class names: itself, or for a `?`
    specifier the stem under each ancestor of the file and the root."""
    if spec.startswith(ANY_ROOT):
        return ancestor_candidates(from_path, spec[len(ANY_ROOT) :])
    return [spec]


@dataclass(frozen=True)
class JvmImport:
    """One import as F1 reads it: the simple name it binds ('' for an on-demand import),
    the class it names or the package or class an on-demand import opens, and its include
    specifiers (`import_specs`), none for a platform import."""

    name: str
    dotted: str
    specs: tuple[str, ...]


class TypeOrigins:
    """F1 for one file: of the repository candidates of a type name the file does not
    declare, those declared in a file the name can come from; none when the file's tree
    has a syntax error, where an import can be invisible. Every test is a set lookup over
    the file's own imports and packages, the live path set and, for Scala, the candidates
    of the file's type names (`type_table`)."""

    __slots__ = (
        "_allowed",
        "_by_name",
        "_elsewhere",
        "_foreign",
        "_from",
        "_has_error",
        "_includes",
        "_lang",
        "_object_scopes",
        "_opened",
        "_origins",
        "_package",
        "_present",
    )

    def __init__(
        self,
        from_path: str,
        lang: str,
        packages: Sequence[str],
        imports: Sequence[JvmImport],
        includes: Collection[str],
        present: Collection[str],
        *,
        has_error: bool,
        type_table: Mapping[str, list[tuple[str, str, str]]] | None = None,
    ) -> None:
        self._from = from_path
        self._lang = lang
        self._has_error = has_error
        self._includes = frozenset(includes)
        self._present = present
        # the single-type imports by the name they bind
        self._by_name: dict[str, list[JvmImport]] = {}
        for imp in imports:
            if imp.name:
                self._by_name.setdefault(imp.name, []).append(imp)
        # the packages and classes whose members a name no import binds may be: the file's
        # own package, then each on-demand import a repository file may hold
        self._package = packages[0] if packages else ""
        self._opened = [self._package, *(i.dotted for i in imports if not i.name and i.specs)]
        self._allowed: dict[str, frozenset[str]] = {}
        self._origins: tuple[frozenset[str], ...] = ()
        self._object_scopes: dict[str, int] = {}
        self._elsewhere: tuple[str, ...] = ()
        self._foreign = False
        if lang == "scala":
            self._scala_origins(packages, [i for i in imports if not i.name], type_table or {})

    def _package_dirs(self, dotted: str) -> list[str]:
        """The directories that hold the files of the package or class `dotted` under the
        file's roots ('' for the root itself): a `?` specifier under each ancestor."""
        if not dotted:
            return roots(source_root(self._from, self._package)[0])
        return [
            d
            for spec in import_specs(self._from, self._package, dotted)
            for d in _spec_dirs(self._from, spec)
        ]

    def _scala_origins(
        self,
        packages: Sequence[str],
        wildcards: list[JvmImport],
        type_table: Mapping[str, list[tuple[str, str, str]]],
    ) -> None:
        """Scala's rule: a wildcard is a repository package when a candidate of one of the
        file's type names lies directly in its directory, or its object's file or package
        object resolved (one of its specifiers' `candidates` is an include); with any other
        wildcard the file is `foreign`, since a wildcard shadows its own package, and so it
        is when no package in force is known. Otherwise a name comes from a file directly in
        a directory of one origin: a wildcard (with the object files it opens), or a package
        in force."""
        if not packages:
            self._foreign = True
            return
        opened = {
            w: [d for spec in w.specs for d in _spec_dirs(self._from, spec.removesuffix(WILDCARD))]
            for w in wildcards
        }
        files = {
            w: [c for spec in w.specs for c in candidates(self._from, spec, "scala")]
            for w in wildcards
        }
        scopes = [c[1].partition("::")[0] for cands in type_table.values() for c in cands]
        for w, dirs in opened.items():
            resolved = any(c in self._includes for c in files[w])
            if not resolved and not any(self._directly_in(sc, dirs) for sc in scopes):
                self._foreign = True
                return
        self._origins = (
            *(frozenset(ds) for ds in opened.values()),
            *(frozenset(self._package_dirs(p)) for p in packages),
        )
        # the object files the wildcards open, each by the first wildcard's origin
        for i, cs in enumerate(files.values()):
            for c in cs:
                if c in self._present:
                    self._object_scopes.setdefault(dotted_scope(c), i)
        # the packages a directory outside every origin may hold a copy of, `.`-led
        self._elsewhere = tuple(
            f".{p}" for p in dict.fromkeys([*(w.dotted for w in wildcards), *packages]) if p
        )

    def _origin(self, scope: str) -> int | None:
        """The index in `_origins` of the first wildcard that opens the object file of scope
        `scope`, else of the first origin that holds a present file of that scope; None for
        none."""
        if (i := self._object_scopes.get(scope)) is not None:
            return i
        return next((i for i, ds in enumerate(self._origins) if self._directly_in(scope, ds)), None)

    def _scala_candidates(self, cands: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
        """Rule 4: the candidates in a file of one origin; none when two origins hold one.
        Scala ranks a wildcard above the file's own package, and an inner wildcard or
        package above an outer one, but imports and packaging blocks are read file-wide:
        outside a definition that holds a wildcard, or outside a block, another origin's
        type is in force. A candidate outside every origin whose directory is dotted like a
        wildcard's package or a package in force, as another sbt subproject's copy of it
        is, counts as an origin of its own: its type may be the one in force, unless its file
        is a Python or TypeScript one (`_copy`)."""
        out: list[tuple[str, str, str]] = []
        origins: set[int] = set()
        for c in cands:
            scope = c[1].partition("::")[0]
            origin = self._origin(scope)
            if origin is not None:
                origins.add(origin)
                out.append(c)
            elif self._copy(scope):
                origins.add(_ELSEWHERE)
        return out if len(origins) == 1 else []

    def _directly_in(self, scope: str, dirs: Collection[str]) -> bool:
        """Whether the file scope `scope` is that of a present file directly in one of
        `dirs`. A directory's scope is its path dotted as written, `scala-2.13` included."""
        for d in dirs:
            prefix = f"{d.replace('/', '.')}." if d else "root."
            stem = scope[len(prefix) :] if scope.startswith(prefix) else ""
            if stem and "." not in stem and self._jvm_file(f"{d}/{stem}" if d else stem):
                return True
        return False

    def _jvm_file(self, base: str) -> bool:
        """Whether `base` with a Java, Kotlin or Scala extension is a present file."""
        return any(f"{base}{ext}" in self._present for ext in EXTENSIONS["scala"])

    def _copy(self, scope: str) -> bool:
        """Whether a candidate of file scope `scope` outside every origin may be in another
        sbt subproject's copy of a wildcard's package or a package in force: its directory
        is dotted like one of them, and its scope, each `.` read as `/`, does not name a
        present Python or TypeScript-family file alone. A directory whose name holds a dot
        (`scala-2.13`) makes the scope name no file, so its candidate counts as a copy."""
        if not f".{scope.rpartition('.')[0]}".endswith(self._elsewhere):
            return False
        base = scope.replace(".", "/")
        return self._jvm_file(base) or not any(
            f"{base}{ext}" in self._present for ext in _PY_TS_EXTENSIONS
        )

    def _files(self, name: str) -> list[str]:
        """The files `name` can come from: those its single-type imports resolved to; for a
        name no import binds and no implicit import gives, the files named after it in the
        own package or an on-demand import's package or class."""
        if self._has_error:
            return []
        bound = self._by_name.get(name)
        if bound is not None:
            return [
                c
                for imp in bound
                for spec in imp.specs
                for c in candidates(self._from, spec, self._lang)
                if c in self._includes
            ]
        if name in IMPLICIT_TYPES[self._lang]:
            return []
        return [
            c
            for d in self._opened
            for spec in import_specs(self._from, self._package, f"{d}.{name}" if d else name)
            for c in candidates(self._from, spec, self._lang)
            if c in self._present
        ]

    def candidates(
        self, name: str, cands: list[tuple[str, str, str]]
    ) -> list[tuple[str, str, str]]:
        """Of `cands` (symbol id, qualified name, kind), those whose file scope (the text
        before the first `::`) is the scope of a file `name` can come from."""
        if self._lang == "scala" and name not in self._by_name:
            if self._has_error or name in IMPLICIT_TYPES["scala"] or self._foreign:
                return []
            return self._scala_candidates(cands)
        allowed = self._allowed.get(name)
        if allowed is None:
            allowed = self._allowed[name] = frozenset(dotted_scope(p) for p in self._files(name))
        return [c for c in cands if c[1].partition("::")[0] in allowed]


__all__ = [
    "ANY_ROOT",
    "EXTENSIONS",
    "IMPLICIT_TYPES",
    "JAVA_LANG_TYPES",
    "LANG_DIRS",
    "PLATFORM_PREFIXES",
    "SCALA_DEFAULT_TYPES",
    "WILDCARD",
    "JvmImport",
    "TypeOrigins",
    "candidates",
    "import_specs",
    "is_platform",
    "resolve_imports",
    "roots",
    "source_root",
    "wanted_paths",
]
