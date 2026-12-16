"""Calibration probes sampled from a code namespace's own units.

A documented function is a query and its answer that the repository already wrote:
the first paragraph of its doc comment says what the unit does, the way a question
about it would. `code.calibrate` embeds each such query against its unit (with the
doc comment taken out, so the answer does not contain the question) and against a
unit from another part of the namespace as it is indexed, doc comment included, since
a wrong hit in a search carries its doc comment too. The thresholds then follow the
repository's own language and vocabulary instead of a fixed corpus.
"""

from __future__ import annotations

import hashlib
import random
import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from server.code.domain.extract.chunker import continuation_prefixes

# not a setting: a paragraph shorter than this names the unit, it does not describe it
_MIN_QUERY_WORDS = 4
# not a setting: a search query is about a sentence; a longer paragraph is cut there
_MAX_QUERY_WORDS = 32
# not a setting: a stratum is a directory two levels deep, the grain a repository's
# components usually sit at
_STRATUM_DEPTH = 2

_LEADER = re.compile(r"^\s*(?:/{2,3}!?|/\*+!?|\*+/?|#+|[rRuUbBfF]{0,2}(?:\"{3}|'{3})|--)\s?")
_TAG = re.compile(r"^[@\\](brief|summary)\s+")
_SECTION = re.compile(
    r"^(?:[@\\:]\w+|(?:Args|Arguments|Returns?|Raises|Yields|Parameters|Example)s?:)"
)
# `end`/`endif` close a block in lower case; a description can start with "End".
_NOT_PROSE = re.compile(r"://|^namespace(?:\s+\w+)?\s*$|(?-i:^(?:end|endif)\b)", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z]{2}")
# not a setting: a doc comment that opens with one of these words is a note to the
# maintainers, not a description. The first word is compared whole -- case folded, with the
# punctuation a marker carries taken off -- so `Hacking around the parser` and `Todos are
# written` describe a unit while `TODO:`, `hack,` and `TODO(bob):` are notes. A tag opens a
# machine-readable line rather than a sentence -- `type:` and the `spdx-` of a license
# identifier -- so a tag is matched as a prefix of the query instead of as a word.
_NOT_DESCRIPTION = ("todo", "fixme", "xxx", "hack", "copyright", "spdx", "noqa", "pylint")
_NOT_DESCRIPTION_TAG = ("type:", "spdx-")
# a marker's own punctuation in the sentence, and the owner annotation it may carry:
# `TODO:`, `hack,`, `TODO(bob):`
_MARKER_TAIL = re.compile(r"[:(]")
_TRAILING_PUNCTUATION = re.compile(r"[.,;:!?']+$")


@dataclass(frozen=True)
class Unit:
    """A function chunk: its path, the text it was embedded from, its doc comment, its
    name, and the rows of that text that hold the doc."""

    path: str
    context_text: str
    doc_comment: str = ""
    name: str = ""
    # the rows of `context_text` that hold the doc, as the chunk reports them
    doc_lines: tuple[int, ...] = ()


@dataclass
class Probes:
    positives: list[tuple[str, str]] = field(default_factory=list)
    distractors: list[tuple[str, str]] = field(default_factory=list)
    # Strata the positives were drawn from: language and directory.
    strata: int = 0


def probe_query(doc_comment: str, name: str = "") -> str:
    """The first paragraph of a doc comment as a search query, or '' when it does not
    describe the unit (too short, a tag, a link, a note to maintainers). A leading `name`
    is dropped: Go opens a doc comment with it, and a question seldom names the unit. A
    note is read from the first word alone, compared whole, so `Hacking ...` describes a
    unit while `hack:` is a note; a tag (`type:`, `spdx-`) is matched as a prefix."""
    words: list[str] = []
    for raw in doc_comment.strip().splitlines():
        # the closer is the two characters `*/`, so a line ending in `src/*` keeps its glob
        line = _TAG.sub("", _LEADER.sub("", raw).strip().removesuffix("*/").strip())
        if not line:
            if words:
                break
            continue
        if _SECTION.match(line):
            break
        if _NOT_PROSE.search(line):
            if words:
                break
            continue
        words.extend(line.split())
    query = " ".join(words).strip("\"' ")
    first, _, rest = query.partition(" ")
    if name and first.rstrip(",.:;") == name:
        query = rest
    parts = query.split()
    if len(parts) < _MIN_QUERY_WORDS:
        return ""
    word = _MARKER_TAIL.split(parts[0], maxsplit=1)[0]
    head = _TRAILING_PUNCTUATION.sub("", word).lower()
    if head in _NOT_DESCRIPTION or query.lower().startswith(_NOT_DESCRIPTION_TAG):
        return ""
    if sum(ch.isalpha() or ch.isspace() for ch in query) < 0.8 * len(query):
        return ""
    return " ".join(parts[:_MAX_QUERY_WORDS])


# the closing token of a block comment or docstring at the end of a line
_CLOSER = re.compile(r"\s*(?:\*+/|\"{3}|'{3})$")


def _doc_prose(doc_comment: str) -> list[str]:
    """The doc's lines that say something, their leaders and closers off."""
    return [
        _CLOSER.sub("", _LEADER.sub("", line)).strip()
        for line in doc_comment.strip().splitlines()
        if _WORD.search(line)
    ]


def without_doc(context_text: str, doc_comment: str, doc_lines: Iterable[int] = ()) -> str | None:
    """`context_text` with its doc taken off, so a probe's positive does not contain its
    own query, or None when the unit cannot be a probe.

    A row comes off only where the chunk's own record puts the doc: the stored
    `doc_comment`, verbatim, opening the text the chunker wrote, and the rows in
    `doc_lines`, which the parser reported (a Python docstring inside the function). No
    other row is read as a comment or rewritten, whatever it looks like.

    A continuation, an empty remainder, and a remainder that still reads any line of the
    doc give None: a string in the body can repeat the doc word for word, and the text
    cannot say which of the two is the doc. The caller draws another unit.
    """
    doc = _doc_prose(doc_comment)
    if not doc:
        return context_text
    head, sep, body = context_text.partition("\n---\n")
    if not sep:
        head, body = "", context_text
    if body.startswith(continuation_prefixes()):
        return None
    drop = set(doc_lines)
    if body.startswith(doc_comment + "\n"):
        drop.update(range(1, doc_comment.count("\n") + 2))
    rows = body.removesuffix("\n").split("\n")
    kept = [line for row, line in enumerate(rows, 1) if row not in drop]
    if any(said in line for said in doc for line in kept):
        return None
    stripped = "\n".join(kept)
    if not stripped.strip():
        return None
    return f"{head}{sep}{stripped}" if sep else stripped


def stratum(path: str) -> tuple[str, str]:
    """(extension, directory two levels deep): the language and the component."""
    p = PurePosixPath(path)
    return p.suffix, "/".join(p.parts[:-1][:_STRATUM_DEPTH])


def _seed(namespace: str) -> int:
    # One namespace draws the same probes on every replica and every rerun of the same
    # index, so two calibrations differ only when the code or the embedder did.
    return int.from_bytes(hashlib.sha256(namespace.encode()).digest()[:8], "big")


def sample_probes(namespace: str, units: list[Unit], pool: list[Unit], *, size: int) -> Probes:
    """At most `size` query/positive pairs from the documented `units`, drawn
    round-robin across strata so no one directory or language dominates, and for each
    query one distractor from `pool` in another stratum (another file when the
    namespace has one stratum)."""
    rng = random.Random(_seed(namespace))
    by_stratum: dict[tuple[str, str], list[tuple[Unit, str]]] = {}
    for unit in units:
        if query := probe_query(unit.doc_comment, unit.name):
            by_stratum.setdefault(stratum(unit.path), []).append((unit, query))
    keys = sorted(by_stratum)
    rng.shuffle(keys)
    for key in keys:
        rng.shuffle(by_stratum[key])
    picked: list[tuple[Unit, str, str]] = []
    while len(picked) < size and any(by_stratum[k] for k in keys):
        for key in keys:
            # a unit whose doc cannot come out cleanly is not a probe: draw the next one
            while by_stratum[key] and len(picked) < size:
                unit, query = by_stratum[key].pop()
                if (
                    positive := without_doc(unit.context_text, unit.doc_comment, unit.doc_lines)
                ) is not None:
                    picked.append((unit, query, positive))
                    break
    probes = Probes(strata=len({stratum(unit.path) for unit, _, _ in picked}))
    # The pool sorted by stratum, then file, is parsed once: the units outside a probe's
    # stratum (or, with one stratum, its file) are the pool less one run, drawn from in
    # place instead of copied per stratum.
    pool_strata = [stratum(o.path) for o in pool]
    order = sorted(range(len(pool)), key=lambda i: (pool_strata[i], pool[i].path))
    sorted_strata = [pool_strata[i] for i in order]
    sorted_paths = [pool[i].path for i in order]
    for unit, query, positive in picked:
        probes.positives.append((query, positive))
        key = stratum(unit.path)
        lo, hi = bisect_left(sorted_strata, key), bisect_right(sorted_strata, key)
        if hi - lo == len(order):
            # one stratum, so the paths are sorted across the whole pool
            lo, hi = bisect_left(sorted_paths, unit.path), bisect_right(sorted_paths, unit.path)
        if rest := len(order) - (hi - lo):
            i = rng.randrange(rest)
            probes.distractors.append(
                (query, pool[order[i if i < lo else i + hi - lo]].context_text)
            )
    return probes
