"""The edits that bring a memory's text up to a rename its link followed, or why none
is offered.

A link that followed its definition to another name or file leaves the memory's text
naming the old one. Whether the name can be swapped in the text depends on how it is
spelled and on the sentence around it, not on the link: the same rename is unambiguous
as a full dotted name, ambiguous as a bare word another definition also bears, and
wrong in any spelling when the sentence is about the name, the place or a past state.
`plan` offers an edit only for a name written as code (`anchor.code_spans`) or a whole
path, and withholds the whole memory for the first of `REASONS` that applies. A path
whose file is still there is edited only where the text writes it as the address of a
definition that left it (`_vacated`): any other mention may be about the file. Nothing
here writes: the link pass applies the edits of a memory of the repository's code
namespace that nobody holds (`server.memory.app.code_renames.revise`), and a principal
applies any other's with memory.update and `if_match_sha256`.

Where the definition is and whether its text changed are two facts. The link pass keeps
a link to a definition whose text changed as it is under the revised text, and writes
the revised `files`, so its plan (`keeps_links`) names the new place whatever the body
did and the link still reads `changed`. Any other write makes the links again from the
new text and keeps `files`: its plan revises a `moved` link only.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from server.code.domain.anchor import (
    Definition,
    Span,
    bare_name,
    code_shaped,
    code_spans,
    local_name,
    mentions,
    names_symbol,
    path_matches,
    resolve,
)
from server.code.domain.python_names import import_forms
from server.core.hashing import served_content_sha256

# Why a memory gets no edit, in the order `plan` reports them: the first that applies.
REASONS = (
    "not_text",  # its value is not one string
    "link_not_settled",  # a link is pending or lost, or changed and not kept by the writer
    "incomplete",  # the caps cut its links: not all of its code is known
    "overloaded",  # an old or new name is one of several definitions under its name
    "quoted_or_literal",  # an old name or path sits in a fenced block, a URL, a quoted
    # string or a longer backticked span
    "prose_occurrence",  # an old name is written as a word of the prose
    "old_name_remains",  # an old name or path stays where no edit reaches it
    "names_several",  # one written name is the old name of more than one link
    "receiver_form",  # `self.name`, and the memory's files do not name its file
    "old_name_still_defined",  # the name as written names a definition at the head, or
    # the old bare name does and the link's code changed as it was renamed
    "new_name_present",  # the text already holds the new name or path
    "dated_claim",  # the memory, or the sentence, is about a point in time
    "about_naming",  # the sentence is about the name or the place itself
    "named_in_key_or_tags",  # the memory_key or a tag holds an old name or path
    "named_in_files",  # `files` names the old path, which memory.update keeps
    "would_unlink",  # the revised memory would not link to all the code it links to now
    "no_code_token",  # the text names no old name or path: nothing to edit
)
# the reason of a memory whose text holds as it is
UNNAMED = REASONS[-1]
# the reasons the links, the labels and `files` give whatever the text says: they
# withhold only a text that names something old
_UNWRITTEN = frozenset({"link_not_settled", "incomplete", "named_in_key_or_tags", "named_in_files"})

# what makes a sentence a statement about a point in time: a commit, a version tag, a
# year, a month, a pull request or issue. `May` is the month only capitalised after
# another word: elsewhere it is the verb.
_DATED = re.compile(
    r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b"
    r"|\bv\d+(?:\.\d+)*\b|\b\d+\.\d+\.\d+\b"
    r"|\b(?:19|20)\d\d\b"
    r"|\b(?:january|february|march|april|june|july|august|september|october|november"
    r"|december)\b|(?<=\w\s)(?-i:May)\b"
    r"|#\d+\b|\b(?:pr|mr|gh)[- ]?\d+\b|\b(?:issue|pull request)s? \d+",
    re.IGNORECASE,
)
# what makes a sentence a statement about the name or the place (English only). Not
# `call` or `calls`: far more often the code is called than named.
_NAMING = re.compile(
    r"\b(?:nam(?:e|es|ed|ing)|renam\w+|called|alias\w*|formerly|used to|replaced"
    r"|moved from|deprecated|legacy|before|previously)\b",
    re.IGNORECASE,
)
# a sentence ends after `.`, `!` or `?` and a space (not after a one-letter abbreviation:
# `e.g.`, `i.e.`), at a blank line (`\r\n` ends a line too) and before a list item; a
# wrapped line goes on
_SENTENCE_END = re.compile(
    r"(?<!\W[A-Za-z]\.)(?<=[.!?])\s+|\n[ \t\r]*\n\s*|\n(?=[ \t]*(?:[-*+]|\d+[.)])[ \t])"
)
_JOIN = re.compile(r"::|\.")
# how a text joins a name to the path that follows it as its file: `name` in `path`,
# `name` (in `path`), `name` (defined in `path`), `name` (declared in `path`),
# `name` (`path`); group 1 is the bracket
_IN_FILE = re.compile(
    r"(?:\(\))?`?(?:\s+in\s+|\s*(\()\s*(?:(?:(?:defined|declared)\s+)?in\s+)?)`?", re.IGNORECASE
)
_CLOSED = re.compile(r"`?\s*\)")
# and to the path before it, where the sentence opens with it (a list item's marker
# apart): In `path`, `name`. An `in` further on places what stands before it.
_IN = re.compile(r"\s*(?:(?:[-*+]|\d+[.)])[ \t]+)?in\s+`?", re.IGNORECASE)
_THEN_NAME = re.compile(r"`?,\s+`?")
# the ordinal the index gives the second and later definitions of one name in a scope
_ORDINAL = re.compile(r"(?<=[^:.])#\d+(?=$|::|\.)")
# the columns that date a memory: its validity ended, or it is about an event
_DATES = ("valid_to", "invalid_at", "temporal_anchor")


class Edit(NamedTuple):
    """Replace `text[start:end]`, which reads `old`, with `new`. The positions count
    Unicode code points, as a Python string index does: a caller that indexes UTF-16
    units or bytes converts them, and checks the slice against `old`."""

    start: int
    end: int
    old: str
    new: str


@dataclass(frozen=True)
class Plan:
    """The edits of one memory's text, all or none, or the reason it gets none."""

    edits: tuple[Edit, ...] = ()
    reason: str = ""
    # the hash memory.get serves for the text the edits are of: memory.update's
    # `if_match_sha256`
    sha256: str = ""
    # the memory's `files` once revised, where the revision swaps an entry (`_refiled`)
    files: tuple[str, ...] | None = None


class _Move(NamedTuple):
    """A link that sits elsewhere than its memory's text says: from, to."""

    was_path: str
    was_name: str
    path: str
    name: str


def written_as(link: Mapping[str, Any]) -> tuple[str, str]:
    """(path, qualified name) the memory's text was written against: the oldest
    identity the link keeps, else its anchor. A definition link that replaced a file
    link was never that file: only an identity of the link's own kind counts."""
    of_symbol = bool(link.get("qualified_name"))
    former = [f for f in link.get("former") or [] if bool(f["name"]) == of_symbol]
    if former:
        return str(former[0]["path"]), str(former[0]["name"])
    return str(link.get("anchored_path") or ""), str(link.get("anchored_name") or "")


def revised(text: str, edits: Sequence[Edit]) -> str:
    """`text` with `edits` applied."""
    out, at = [], 0
    for e in sorted(edits):
        out += [text[at : e.start], e.new]
        at = e.end
    return "".join(out) + text[at:]


def plan(
    text: str | None,
    memory: Mapping[str, Any],
    links: Sequence[Mapping[str, Any]],
    by_name: Mapping[str, Sequence[Definition]],
    *,
    gone: Collection[str] = (),
    rules: str,
    keeps_links: bool = False,
) -> Plan:
    """The edits that make `text` (a memory's value; None when it is not a string) name
    its code where the code is now, or the reason none is offered.

    `memory` is its head (`files`, `memory_key`, `tags`, the columns that date it) and
    `links` the links made from it as it is now. `by_name` holds the index's definitions
    at the head under every bare name the text mentions or writes as code and every old
    and new name;
    `gone` the old paths the head no longer has; `rules` the fingerprint rules in force.
    An old path the text writes only as the address of definitions that left it, and
    where the memory holds nothing else, is edited as a gone one is (`_vacated`). Which
    links are revised depends on what the writer does with them, `keeps_links`:

    - False, a principal's write: it makes every link again from the new text, where a
      link reads `fresh`, and keeps `files`. A link in state `moved` is revised, when
      every link is on its baseline (`_settled`).
    - True, the link pass's own write: it also keeps a link to a definition whose text
      changed as it is (`_kept`), and writes `files`. Such a link is revised as a
      `moved` one is, unless another definition may be the one its memory is about
      (`_has_another_heir`), and an entry of `files` that names a gone old path is
      swapped for the new one (`_refiled`, the plan's `files`)."""
    if text is None:
        return Plan(reason="not_text")
    why: set[str] = set()
    if not all(_settled(a, rules) or _kept(a, rules, keeps_links) for a in links):
        why.add("link_not_settled")
    if not all(a["complete"] for a in links):
        why.add("incomplete")
    listed = [str(f) for f in memory.get("files") or []]
    spans, quoted = code_spans(text)
    edits: dict[tuple[int, int], Edit] = {}
    moves: list[_Move] = []
    for a in links:
        kept = _kept(a, rules, keeps_links)
        if (a["state"] == "moved" or kept) and (m := _move(a)):
            moves.append(m)
            if kept and _has_another_heir(a, m, by_name):
                why.add("old_name_still_defined")
    addresses = _addresses(text, moves, spans)
    naming = _naming(spans, by_name)
    held = {str(a["path"]) for a in links}
    left = {*gone, *_vacated(moves, addresses, spans, by_name, naming, held)}
    files = _refiled(listed, moves, left) if keeps_links else listed
    for m in moves:
        alive = m.was_path not in left
        why |= _in_labels(memory, m, alive)
        if m.name:
            housed = addresses[m.was_path].names
            why |= _renamed(text, m, moves, spans, quoted, by_name, files, housed, edits)
        if m.was_path != m.path:
            why |= _repathed(text, m, quoted, files, alive, edits)
    why |= _old_modules(text, moves, list(edits), [(s.start, s.end) for s, _ in naming], quoted)
    if edits:
        why |= _about(text, memory, edits.values(), naming)
        why |= _unlinked(revised(text, list(edits.values())), links, by_name, files)
    elif why <= _UNWRITTEN:
        return Plan(reason=UNNAMED)
    for reason in REASONS:
        if reason in why:
            return Plan(reason=reason)
    return Plan(
        edits=tuple(sorted(edits.values())),
        sha256=served_content_sha256(text),
        files=tuple(files) if files != listed else None,
    )


def _settled(link: Mapping[str, Any], rules: str) -> bool:
    """The link is at its code, on the text its memory was written against, hashed
    under the rules in force."""
    return (
        link["state"] in ("fresh", "moved")
        and not link["carried"]
        and link["body_hash"] == link["checked_hash"]
        and link["fingerprint_version"] == rules
    )


def _kept(link: Mapping[str, Any], rules: str, keeps_links: bool) -> bool:
    """The link is at a definition whose text changed since its memory was written (its
    renamed class carried it, or its own text was edited), hashed under the rules in
    force, and the writer keeps it under the revised text (`keeps_links`): its baseline
    and its state stay, so naming where it is hides no change. A link to a file is made
    again from the names the text cites: a changed one is not kept."""
    return (
        keeps_links
        and link["state"] == "changed"
        and bool(link["qualified_name"])
        and link["fingerprint_version"] == rules
    )


def _has_another_heir(
    link: Mapping[str, Any], m: _Move, by_name: Mapping[str, Sequence[Definition]]
) -> bool:
    """A definition whose text changed as it took another name inside its module was
    followed on a close text or with its class, not token for token: another definition
    at the head that bears its old bare name may be the one the memory is about (a copy
    kept under the old name, the definition nested in a new one, the same method of a
    sibling class). Not asked of a definition that kept its name inside its module, nor
    of a method its renamed class carried with its own text as written: the name, or the
    tokens, tell it."""
    if local_name(m.was_name, m.was_path) == local_name(m.name, m.path):
        return False
    if link["carried"] and link["body_hash"] == link["checked_hash"]:
        return False
    return any(
        (d.path, d.qualified_name) != (m.path, m.name)
        for d in by_name.get(bare_name(m.was_name), ())
    )


def _refiled(files: Sequence[str], moves: Sequence[_Move], left: Collection[str]) -> list[str]:
    """`files` with each entry that names an old path of `moves` the memory no longer
    holds (`left`: the head has no such file, or the text names it only as the address
    of definitions that left it) naming the path those links are at now. An entry whose
    links went to more than one file stays as it is, and withholds the memory
    (`named_in_files`)."""
    out = []
    for f in files:
        to = {
            m.path
            for m in moves
            if m.was_path in left and path_matches(m.was_path, f) and not path_matches(m.path, f)
        }
        out.append(to.pop() if len(to) == 1 else f)
    return list(dict.fromkeys(out))


def _move(link: Mapping[str, Any]) -> _Move | None:
    """Where `link` was written and where it is; None for one back where it was."""
    was, now = written_as(link), (str(link["path"]), str(link["qualified_name"]))
    return _Move(*was, *now) if was[0] and was != now else None


def _forms(path: str, qualified_name: str) -> tuple[str, ...]:
    """The dotted names a text may spell the definition by, the qualified name first."""
    dotted = qualified_name.replace("::", ".")
    return tuple(dict.fromkeys((dotted, *import_forms(path, qualified_name.split("::")))))


def _respelled(written: str, m: _Move) -> str:
    """`written`, a spelling of the old name, as the same spelling of the new one, joined
    as `written` joins it. A name written inside its module (`get`, `Reader.get`) keeps
    as many segments. One written with its module names the whole new name inside the
    new module, under as many module segments, and under the whole module when it wrote
    the whole old one: a full dotted name stays one, also where no part of it is the
    module (C and C++)."""
    dotted = written.replace("::", ".")
    old, new = _forms(m.was_path, m.was_name), _forms(m.path, m.name)
    at = next((i for i, f in enumerate(old) if f == dotted or f.endswith("." + dotted)), 0)
    was_local = local_name(m.was_name, m.was_path).split(".")
    local = local_name(m.name, m.path).split(".")
    joins = _JOIN.findall(written)
    over = len(joins) + 1 - len(was_local)  # the module segments it wrote
    if dotted == old[0]:
        parts = new[0].split(".")
    elif over <= 0:
        parts = local[-(len(joins) + 1) :]
    else:
        module = new[min(at, len(new) - 1)].split(".")[: -len(local)]
        whole = over >= len(old[at].split(".")) - len(was_local)
        parts = (module if whole else module[-over:]) + local
    # its own joins, from the right; a longer name repeats its first
    joins = joins[:1] * (len(parts) - 1 - len(joins)) + joins
    joins = joins[len(joins) - (len(parts) - 1) :]
    return parts[0] + "".join(j + p for j, p in zip(joins, parts[1:], strict=True))


def _renamed(
    text: str,
    m: _Move,
    moves: Sequence[_Move],
    spans: Sequence[Span],
    quoted: Sequence[tuple[int, int]],
    by_name: Mapping[str, Sequence[Definition]],
    files: Sequence[str],
    housed: Collection[tuple[int, int]],
    edits: dict[tuple[int, int], Edit],
) -> set[str]:
    """Add to `edits` the names in `text` that spell the old definition of `m` and not
    the new one, each as the same spelling of the new one; the reasons they withhold.
    `housed` are the names the text gives the old path of `m` as their file."""
    was, now = _plain(m.was_name), _plain(m.name)
    old, new = bare_name(was), bare_name(now)
    mine = [
        s
        for s in spans
        if names_symbol(s.name, was, m.was_path) and not names_symbol(s.name, now, m.path)
    ]
    if (was, now) != (m.was_name, m.name):
        # one of several under its name: withheld where the text writes the old one
        return {"overloaded"} if mine or (old != new and _word(old).search(text)) else set()
    why: set[str] = set()
    for s in mine:
        to = _respelled(s.name, m)
        if s.receiver and not any(path_matches(p, f) for f in files for p in (m.was_path, m.path)):
            why.add("receiver_form")
        within = (m.was_path, m.path) if (s.start, s.end) in housed else ()
        if _names_another(s.name, m, by_name, within):
            why.add("old_name_still_defined")
        at = resolve(to, by_name.get(new, ()), files)
        if at is None or (at.path, at.qualified_name) != (m.path, m.name):
            why.add("would_unlink")
        if edits.setdefault((s.start, s.end), Edit(s.start, s.end, s.name, to)).new != to:
            why.add("names_several")
    # a move keeps the bare name valid: only the spellings it replaces may be left over
    olds = [old] if old != new else sorted({s.name for s in mine})
    news = [new] if old != new else sorted({_respelled(s.name, m) for s in mine})
    # a name that ends in an old spelling holds as it is when it names another
    # definition at the head, and is edited by the link whose old definition it names
    others = [
        s
        for s in spans
        if _names_another(s.name, m, by_name)
        or any(x != m and x.name and names_symbol(s.name, x.was_name, x.was_path) for x in moves)
    ]
    why |= _left_over(text, olds, [*mine, *others], spans, quoted)
    if mine and any(_word(t).search(text) for t in news):
        why.add("new_name_present")
    return why


def _names_another(
    name: str, m: _Move, by_name: Mapping[str, Sequence[Definition]], within: Collection[str] = ()
) -> bool:
    """`name` as written names a definition at the head other than the one `m` is at. A
    name the text gives a file (`_address`) names only a definition of the files
    `within`: the one it was written in and the one `m` is in now."""
    return any(
        names_symbol(name, _plain(d.qualified_name), d.path)
        for d in by_name.get(bare_name(name), ())
        if (d.path, d.qualified_name) != (m.path, m.name) and (not within or d.path in within)
    )


class _Address(NamedTuple):
    """How a text writes one old path: the names it gives that path as their file (their
    spans), and whether it writes the path whole at least once and never otherwise."""

    names: frozenset[tuple[int, int]]
    only: bool


def _whole_path(path: str) -> re.Pattern[str]:
    """`path` written whole: not in a longer one, before a line number or in a test id."""
    return re.compile(rf"(?<![\w./-]){re.escape(path)}(?![\w/-]|\.\w|:\d|::)")


def _address(text: str, path: str, went: Sequence[_Move], spans: Sequence[Span]) -> _Address:
    """How `text` writes `path`, the old path of the definition links `went`. The path
    is the address of a name where the text joins the two: `name` in `path`, `name`
    (`path`), `name` (in `path`), `name` (defined in `path`), `name` (declared in
    `path`), In `path`, `name` at the start of a sentence, the name written as code and
    spelling an old definition of `went`; or `path:name`, where no edit reaches the
    name, so it must spell that definition where it is now as well. Any other mention
    of the path (alone, in a list, after `see`, after an `in` that places something
    else) may be about the file."""
    mine = [s for s in spans if any(names_symbol(s.name, _plain(m.was_name), path) for m in went)]
    after_colon = _held_spellings(went)
    names: set[tuple[int, int]] = set()
    found = joined = 0
    for o in _whole_path(path).finditer(text):
        found += 1
        closed = _CLOSED.match(text, o.end()) is not None
        led = _IN.fullmatch(text, _sentence_start(text, o.start()), o.start()) is not None
        mates = [
            s
            for s in mine
            if ((j := _IN_FILE.fullmatch(text, s.end, o.start())) and (closed or not j[1]))
            or (led and _THEN_NAME.fullmatch(text, o.end(), s.start - len(s.receiver)))
        ]
        names.update((s.start, s.end) for s in mates)
        joined += bool(mates or (after_colon and after_colon.match(text, o.end())))
    return _Address(frozenset(names), 0 < found == joined)


def _addresses(text: str, moves: Sequence[_Move], spans: Sequence[Span]) -> dict[str, _Address]:
    """How `text` writes each old path of `moves`, for the definitions written there."""
    return {
        path: _address(text, path, [m for m in moves if m.was_path == path and m.name], spans)
        for path in {m.was_path for m in moves}
    }


def _held_spellings(went: Sequence[_Move]) -> re.Pattern[str] | None:
    """`:name` for each spelling inside its module that a definition of `went` has both
    where it was written and where it is: its name with as many of its scopes as the
    move kept. None when no definition kept its name."""
    spelled: set[str] = set()
    for m in went:
        was = local_name(_plain(m.was_name), m.was_path).split(".")
        now = local_name(_plain(m.name), m.path).split(".")
        kept = 0
        while kept < min(len(was), len(now)) and was[-1 - kept] == now[-1 - kept]:
            kept += 1
        spelled.update(r"(?:\.|::)".join(map(re.escape, was[-n:])) for n in range(1, kept + 1))
    if not spelled:
        return None
    return re.compile(rf":(?:{'|'.join(sorted(spelled, key=len, reverse=True))})(?!\w|\.\w|::)")


def _vacated(
    moves: Sequence[_Move],
    addresses: Mapping[str, _Address],
    spans: Sequence[Span],
    by_name: Mapping[str, Sequence[Definition]],
    naming: Sequence[tuple[Span, list[Definition]]],
    held: Collection[str],
) -> set[str]:
    """The old paths of `moves` that the text writes only as the address of definitions
    that left them (`addresses`), all for one other file, while the memory holds nothing
    else at that path: no link is there (`held`, the paths its links are at), at the
    head the file defines none of their old bare names, and every other name the text
    writes as code names a definition of another file (`naming`). The text names such a
    path for the definition and not for the file, so the path follows the definition as
    one the head no longer has: it is edited, and the link pass swaps its entry of
    `files`. A name written as code that the index has no definition for (a constant,
    a name of another repository) may be one of that file: no path follows. A
    backticked path with no directory (`conftest.py`) reads as a name and is the path."""
    out: set[str] = set()
    old = [m for m in moves if m.name]
    known = {(s.start, s.end) for s, _ in naming}
    paths = {p for m in moves for p in (m.was_path, m.path)}
    if any(
        (s.start, s.end) not in known
        and s.name not in paths
        and not any(names_symbol(s.name, _plain(m.was_name), m.was_path) for m in old)
        for s in spans
    ):
        return out
    taken = {*held, *(d.path for _, named in naming for d in named)}
    for path in {m.was_path for m in moves if m.was_path != m.path} - taken:
        went = [m for m in moves if m.was_path == path]
        named = {bare_name(m.was_name) for m in went}
        if (
            all(m.name for m in went)
            and len({m.path for m in went}) == 1
            and not any(d.path == path for n in named for d in by_name.get(n, ()))
            and addresses[path].only
        ):
            out.add(path)
    return out


def _naming(
    spans: Sequence[Span], by_name: Mapping[str, Sequence[Definition]]
) -> list[tuple[Span, list[Definition]]]:
    """The names of `spans` that name a definition at the head as they are written,
    each with the definitions it names."""
    out = []
    for s in spans:
        named = [
            d
            for d in by_name.get(bare_name(s.name), ())
            if names_symbol(s.name, _plain(d.qualified_name), d.path)
        ]
        if named:
            out.append((s, named))
    return out


def _plain(qualified_name: str) -> str:
    """`qualified_name` without the index's ordinals: `Reader#2::get` is a `Reader::get`."""
    return _ORDINAL.sub("", qualified_name)


def _word(spelling: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(spelling)}(?!\w)")


def _inside(regions: Sequence[tuple[int, int]], start: int, end: int) -> tuple[int, int] | None:
    """The first of `regions` that holds start..end."""
    return next(((a, b) for a, b in regions if a <= start and end <= b), None)


def _left_over(
    text: str,
    olds: Sequence[str],
    covered: Sequence[Span],
    spans: Sequence[Span],
    quoted: Sequence[tuple[int, int]],
) -> set[str]:
    """Why an old spelling withholds the memory, unless it ends one of the `covered`
    names: those an edit replaces and those that name other code."""
    why: set[str] = set()
    for spelling in olds:
        for o in _word(spelling).finditer(text):
            if any(s.start <= o.start() and o.end() == s.end for s in covered):
                continue
            if _inside(quoted, *o.span()):
                why.add("quoted_or_literal")
            elif any(s.start <= o.start() and o.end() <= s.end for s in spans):
                # `Reader.get` still holds the old `Reader`; `cfg.read_rows()` names nothing
                why.add("old_name_remains")
            else:
                why.add("prose_occurrence" if code_shaped(spelling) else "old_name_remains")
    return why


def _modules(path: str, qualified_name: str) -> set[str]:
    """The dotted spellings of the module a definition is in: whole, and from each of
    its segments on."""
    local = "." + local_name(qualified_name, path)
    out: set[str] = set()
    for form in _forms(path, qualified_name):
        parts = form.removesuffix(local).split(".") if form.endswith(local) else []
        out.update(".".join(parts[i:]) for i in range(len(parts)))
    return out


def _old_modules(
    text: str,
    moves: Sequence[_Move],
    edited: Sequence[tuple[int, int]],
    held: Sequence[tuple[int, int]],
    quoted: Sequence[tuple[int, int]],
) -> set[str]:
    """Why a module a definition of `moves` left withholds the memory: `text` writes it,
    over more than one segment, outside the `edited` spans (an import, a sentence about
    the place), so the revised text would name both places. One segment is as often a
    word of the prose, and a name written as code that names a definition at the head
    (`held`: another one still in that module) holds as it is."""
    why: set[str] = set()
    for m in moves:
        left = _modules(m.was_path, m.was_name) - _modules(m.path, m.name) if m.name else set()
        for module in (x for x in left if "." in x):
            spelled = re.escape(module).replace(r"\.", r"(?:\.|::)")
            for o in re.finditer(rf"(?<!\w){spelled}(?!\w)", text):
                if not _inside(edited, *o.span()) and not _inside(held, *o.span()):
                    literal = _inside(quoted, *o.span())
                    why.add("quoted_or_literal" if literal else "old_name_remains")
    return why


def _repathed(
    text: str,
    m: _Move,
    quoted: Sequence[tuple[int, int]],
    files: Sequence[str],
    alive: bool,
    edits: dict[tuple[int, int], Edit],
) -> set[str]:
    """Add to `edits` the whole old path of `m` wherever `text` writes it, when the
    memory no longer holds that file (`alive` False: the head has none, or the text
    names it only as the address of definitions that left it); the reasons its path
    withholds. A path in a longer one, before a line number or in a test id, and the
    old file's bare name, are left over; so is every one while the old file is still
    there and the text may be about the file."""
    why: set[str] = set()
    mine: list[tuple[int, int]] = []
    for o in () if alive else _whole_path(m.was_path).finditer(text):
        within = _inside(quoted, *o.span())
        # a backticked path is quoted as a whole: it is the token
        ticked = within == (o.start() - 1, o.end() + 1) and text[o.start() - 1] == "`"
        if within is None or ticked:
            mine.append(o.span())
            edits[o.span()] = Edit(*o.span(), m.was_path, m.path)
    was_file, file = m.was_path.rsplit("/", 1)[-1], m.path.rsplit("/", 1)[-1]
    left = [re.compile(re.escape(m.was_path))]
    if was_file not in (file, m.was_path):
        left.append(re.compile(rf"(?<![\w./-]){re.escape(was_file)}(?![\w-])"))
    for rx in left:
        for o in rx.finditer(text):
            if _inside(mine, *o.span()):
                continue
            literal = not alive and _inside(quoted, *o.span())
            why.add("quoted_or_literal" if literal else "old_name_remains")
    # the new path inside a longer one (`test/src/util.py`, `src/util.pyc`) is another file
    present = rf"(?<![\w.-])(?<![\w-]/){re.escape(m.path)}(?![\w-]|\.\w)"
    if mine and re.search(present, text):
        why.add("new_name_present")
    if not alive and any(
        path_matches(m.was_path, f) and not path_matches(m.path, f) for f in files
    ):
        why.add("named_in_files")
    return why


def _in_labels(memory: Mapping[str, Any], m: _Move, alive: bool) -> set[str]:
    """`named_in_key_or_tags` when the memory's key or a tag (stored lowercased) holds
    the old bare name of `m`, or its old path once the head no longer has that file
    (`alive` False): an edit of the text leaves them."""
    labels = [str(memory.get("memory_key") or ""), *(str(t) for t in memory.get("tags") or [])]
    old, new = bare_name(m.was_name), bare_name(m.name)
    held = []
    if old and old != new:
        held.append(re.compile(rf"(?<![A-Za-z0-9_]){re.escape(old)}(?![A-Za-z0-9_])", re.I))
    if m.was_path != m.path and not alive:
        held.append(re.compile(re.escape(m.was_path), re.I))
    return {"named_in_key_or_tags"} if any(rx.search(t) for rx in held for t in labels) else set()


def _sentence_start(text: str, at: int) -> int:
    """Where the sentence of `text` that holds position `at` starts."""
    return max((b.end() for b in _SENTENCE_END.finditer(text, 0, at)), default=0)


def _sentence(text: str, at: int) -> str:
    """The sentence of `text` that holds position `at`."""
    end = _SENTENCE_END.search(text, at)
    return text[_sentence_start(text, at) : end.start() if end else len(text)]


def _about(
    text: str,
    memory: Mapping[str, Any],
    edits: Collection[Edit],
    naming: Sequence[tuple[Span, list[Definition]]],
) -> set[str]:
    """The reasons the sentences `edits` change, or the memory's own dates, withhold
    them: a claim about a point in time, or about the name itself, is right as it is.
    `naming` are the names the text writes as code that name a definition at the head."""
    why: set[str] = set()
    if any(memory.get(column) for column in _DATES):
        why.add("dated_claim")
    # without the names of code themselves: the edited ones, and a dotted one the edit
    # leaves that names a definition. A path under `v2/` dates nothing, and the module
    # `legacy` of `pkg.legacy.match` says nothing about the name. Any other backticked
    # word is read as prose: a commit hash, `v2.x`, and a `name` or `deprecated` whatever
    # definition bears that word.
    code = [s for s, _ in naming if _JOIN.search(s.name)]
    names = {(e.start, e.end) for e in edits} | {(s.start, s.end) for s in code}
    rest = revised(text, [Edit(a, b, "", " " * (b - a)) for a, b in names])
    for sentence in {_sentence(rest, e.start) for e in edits}:
        if _DATED.search(sentence):
            why.add("dated_claim")
        if _NAMING.search(sentence):
            why.add("about_naming")
    return why


def _unlinked(
    text: str,
    links: Sequence[Mapping[str, Any]],
    by_name: Mapping[str, Sequence[Definition]],
    files: Sequence[str],
) -> set[str]:
    """`would_unlink` when `text` (the revised one) would not be linked to every
    definition and file `links` are at: each name resolved as the link pass resolves it
    (`anchor.resolve`), each file link named by `files`."""
    named = set()
    for mention in mentions(text, cap=len(text)):
        d = resolve(
            mention.name, by_name.get(bare_name(mention.name), ()), files, in_prose=mention.in_prose
        )
        if d is not None:
            named.add((d.path, d.qualified_name))
    for a in links:
        if a["qualified_name"]:
            kept = (a["path"], a["qualified_name"]) in named
        else:
            kept = any(path_matches(a["path"], f) for f in files)
        if not kept:
            return {"would_unlink"}
    return set()
