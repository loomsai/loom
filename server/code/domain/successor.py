"""The definition a linked one became when its name is gone: renamed alone (its shape is
the same), renamed with its body edited, or carried by a renamed class.

A rename with an edit cannot always be told from a removal plus an unrelated addition, so
a successor is named only on corroborated evidence: one new definition in the same scope
(or the scope's own successor) close to the old text, and in its place among the
definitions that stayed. When new definitions there may be it but none certainly is, the
answer is uncertain, never a removal. When no declaration of them has a text close to it,
under any name, it is not among them (`unmatched`): it may still have moved to another
file.

The definition may also have been renamed as it moved to another file or scope
(`elsewhere`): among the definitions the changed files did not have before, the one with
its exact shape, which is looked for first; then the one of its own name with a close
text, or the one whose text is nearly its own under any name. Its exact shape under a
name a file already had for another text is new there too (`retaken`). A small definition
is told by its shape alone only with its scope: from module level under a name of its own
words or one that holds them, and with its class otherwise; and by its text under another
name only token for token.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from server.code.domain.anchor import Definition, bare_name, local_name, unnumbered

# how close the old and new text, names blanked, must be for an edited rename
_CLOSE = 0.6
# and for one found by its text alone, under another name in another file or scope: a
# tenth of its tokens may differ (a parameter, a callee renamed with it)
_NEAR = 0.9
# the share of a class's members a renamed class must keep to be its successor, and how
# many at least: one shared name is the method itself, no evidence about the class
_KEPT_MEMBERS = 0.5
_MIN_SHARED = 2
_TOKEN = re.compile(r"\w+|[^\w\s]")
# below this many tokens two definitions look alike by their shape alone: the new name
# must be kin to the old (`_kin`: `fetch_rows` -> `load_rows`, not -> `warm_up`)
_SMALL = 30
# a name's words; an operator's symbol is one (`operator+` is not `operator-`)
_WORD = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+|[^\w\s]+")
# the work one comparison may take: token by token up to this many tokens a side, line by
# line up to this many lines; past that the two are not compared and the answer is unsure
_MAX_TOKENS = 600
_MAX_LINES = 400
# the lines a definition is searched for by in a range too wide to read whole
# (`own_lines`): this many of its longest, each of this many characters or more
_OWN_LINES = 3
_MIN_OWN_LINE = 12
# the kinds that make a scope a class (a namespace or module is never renamed into one)
_CLASS_KINDS = {"class", "struct", "interface", "trait", "record", "enum"}


@dataclass(frozen=True)
class Successor:
    definition: Definition | None
    # the shape matched: only the name changed. With no definition, in another file or
    # scope: its shape is there, under more than one name or with another claimant
    exact: bool = False
    # new definitions in its scope may be it; none certainly is
    uncertain: bool = False
    # uncertain, and no declaration of those definitions has a text close to it
    unmatched: bool = False
    # carried by its renamed class: what surrounds it changed, so it reads changed
    carried: bool = False


@dataclass(frozen=True)
class Side:
    """One file at one commit: its definitions and its lines."""

    path: str
    defs: Sequence[Definition]
    lines: Sequence[str]

    def text(self, d: Definition) -> str:
        return "\n".join(self.lines[max(0, d.start_line - 1) : d.end_line])


def own_lines(was: Definition, before: Side) -> list[str]:
    """The lines that tell `was`'s text among the files of a range: its `_OWN_LINES`
    longest that do not hold its name (a rename rewrites those), without their
    indentation (a move changes it). A definition moved whole takes them along. A line
    with a NUL byte is none of them: git takes each as an argument, which cannot hold
    one."""
    name = re.compile(r"(?<!\w)" + re.escape(_bare(was)) + r"(?!\w)")
    lines = {line.strip() for line in before.lines[max(0, was.start_line - 1) : was.end_line]}
    told = [
        line
        for line in lines
        if len(line) >= _MIN_OWN_LINE and "\x00" not in line and not name.search(line)
    ]
    return sorted(told, key=lambda line: (-len(line), line))[:_OWN_LINES]


def _scope_of(d: Definition) -> str:
    """The class or namespace a definition is declared in, without its module."""
    return local_name(d.qualified_name, d.path).rpartition(".")[0]


def successor(was: Definition, before: Side, now: Side) -> Successor:
    """What `was` (in `before`) is in `now`, where its qualified name is gone."""
    # new since the check: by the name inside its module, so a file move renames nothing
    seen = {_unnumbered(d) for d in before.defs}
    fresh = []
    for d in now.defs:  # the first definition of each new name
        if (name := _unnumbered(d)) not in seen:
            seen.add(name)
            fresh.append(d)
    scope = _scope_of(was)
    target, scope_unsure = scope, False
    if scope and scope not in {_scope_of(d) for d in now.defs} | _names(now):
        target, scope_unsure = _renamed_scope(scope, before, now)
    # the other definitions gone from its scope: one new definition is the successor of
    # one of them at most, and a rename alone of another is that one's
    rivals = [
        d
        for d in _removed(before, now)
        if _unnumbered(d) != _unnumbered(was) and _scope_of(d) == scope
    ]
    in_scope = [d for d in fresh if _scope_of(d) == target]
    # a method keeps what surrounds it only when the class changed nothing but its name
    carried = target != scope and not _renamed_alone(scope, target, before, now)
    if target != scope:
        namesake, rivals, in_scope = _across_renamed_class(was, rivals, in_scope)
        if namesake is not None:
            # moved with its class only when its own text is the same too
            same = bool(was.shape.exact) and namesake.shape.exact == was.shape.exact
            return Successor(namesake, exact=same and not carried, carried=carried)
    taken = {r.shape.exact for r in rivals if r.shape.exact and r.shape.exact != was.shape.exact}
    pool = [d for d in in_scope if d.shape.exact not in taken]
    for found, exact in (
        ([d for d in pool if was.shape.exact and d.shape.exact == was.shape.exact], True),
        ([d for d in pool if _loose(was, d)], False),
    ):
        if (
            len(found) == 1
            and _related(was, found[0], before)
            and not any(_loose(r, found[0]) for r in rivals)
        ):
            return Successor(found[0], exact=exact, carried=carried)
        if found:
            return Successor(None, uncertain=True)
    scores = [(d, close_to(was, d, before, now)) for d in pool]
    close = [d for d, ok in scores if ok]
    unknown = any(ok is None for _, ok in scores)
    if (
        len(close) == 1
        and not unknown
        and not any(_maybe_close(r, close[0], before, now) for r in rivals)
    ):
        if len(pool) == 1 or _in_place(was, close[0], before, now):
            return Successor(close[0], carried=target != scope)
    if close or unknown or scope_unsure:
        return Successor(None, uncertain=True)
    # a rival's rename alone, that is still close (or too long to tell) to this one too:
    # it may be either
    contested = any(
        _loose(was, d) or _maybe_close(was, d, before, now)
        for d in in_scope
        if d.shape.exact in taken
    )
    # new definitions there and no text of theirs close to it: it is not among them
    unmatched = bool(pool) and not contested and _none_close(was, in_scope, before, now)
    return Successor(None, uncertain=bool(pool) or contested, unmatched=unmatched)


def elsewhere(
    was: Definition,
    before: Side,
    new: Sequence[Side],
    gone: Sequence[Side],
    kept: Sequence[Side] = (),
    *,
    edited: bool = True,
    replaced: Sequence[Definition] = (),
) -> Successor:
    """What `was` (in `before`) became in another file or scope. `new` holds, file by
    file, the definitions a file did not define before; `gone` those whose name left
    their file, `was` among them: one new definition is the successor of one of them at
    most; `kept` those the changed files still define under a name they had, which never
    inherit a link whatever their text, but for the `replaced` ones: those of `retaken`
    whose name held another text before, new definitions under an old name.

    The one with its exact shape is it renamed alone: the only answer without `edited`.
    Else the one of its own name with a close text is it edited, when no definition of
    that name that stayed is close too (`_same_name`); else the one whose text is nearly
    its own, under any name (`_nearly`). A small definition is told by its shape only
    with its scope (`_may_be`), and by a text under another name only token for token.
    A member is carried unless its class came with it unchanged. Several that may be
    it, or one another removed definition may have become, are uncertain."""
    small = _small(was, before)
    left = next((side for side in gone if side.path == before.path), None)
    had = {side.path: side for side in kept}
    took = {(d.path, d.qualified_name) for d in replaced}
    arrived = [
        (d, side)
        for side in new
        for d in side.defs
        if not small or _may_be(was, before, d, side, had.get(side.path), left)
    ]
    arrived += [(d, s) for s in kept for d in s.defs if (d.path, d.qualified_name) in took]
    rivals = [
        (r, side)
        for side in gone
        for r in side.defs
        if (side.path, r.qualified_name) != (before.path, was.qualified_name)
    ]
    found = _same_shape(was, before, arrived, [r for r, _ in rivals])
    if found is not None or not edited:
        return found or Successor(None)
    stayed = [(d, s) for s in kept for d in s.defs if (d.path, d.qualified_name) not in took]
    found = _same_name(was, before, arrived, rivals, stayed)
    if found.definition is not None or found.uncertain:
        return found
    return _nearly(was, before, arrived, rivals, stayed, 1.0 if small else _NEAR)


def retaken(was: Definition, before: Side, kept: Sequence[Side]) -> list[Definition]:
    """The definitions of `kept` that hold `was`'s tokens. One whose name held another
    text before is `was` put under a name its file already had (`SyncClient` moved in as
    `Client` while the `Client` there became `AsyncClient`): the caller reads what the
    name held and hands those to `elsewhere` as `replaced`. One that held these tokens
    already is a copy that was there. None for a small `was`: two stubs have one shape,
    and a name that stayed vouches for neither."""
    if not was.shape.exact or _small(was, before):
        return []
    return [d for side in kept for d in side.defs if d.shape.exact == was.shape.exact]


def _may_be(
    was: Definition, before: Side, d: Definition, now: Side, had: Side | None, left: Side | None
) -> bool:
    """Whether a small `was` may be `d` in another file or scope. Under `_SMALL` tokens
    a text is mostly its signature, and two stubs have one shape. From module level its
    name is its own: it goes into any scope under a name of its own words
    (`_read_rows`, `read_rows_v2`), and to the module level of another file under a
    name grown from them (`_grown`; in its own file `successor` decides). A member's
    name is one any class may define (`__iter__`, `close`): it goes only with its
    class (`_with_its_class`), under a name the search of its own file would take
    (`_kin`)."""
    a, b = _words(was.name), _words(d.name)
    same = bool(a) and _unversioned(a) == _unversioned(b)
    scope, target = _scope_of(was), _scope_of(d)
    if not scope:
        return same or (not target and now.path != before.path and _grown(a, b))
    if not target or not (same or _kin(was, d)):
        return False
    return _with_its_class(was, before, d, now, had, left)


def _grown(a: list[str], b: list[str]) -> bool:
    """One name is the other with words before or after it (`ClassicConvCToBool` for
    `ConvCToBool`): what a definition is called once it stands beside another of its
    name. A name of one word is held by any name about the same thing (`Error` by
    `ReadError`, `fetch` by `fetch_rows`): it grows by a number alone (`D2` for `D`)."""
    short, long = sorted((a, b), key=len)
    if not short or len(short) == len(long):
        return False
    if long[: len(short)] == short:
        more = long[len(short) :]
    elif long[-len(short) :] == short:
        more = long[: -len(short)]
    else:
        return False
    return len(short) > 1 or all(w.isdigit() for w in more)


def _with_its_class(
    was: Definition, before: Side, d: Definition, now: Side, had: Side | None, left: Side | None
) -> bool:
    """`d`'s class (or enclosing function) is the one `was` was in. Once no member of
    that one is left in its file (`left`: what the file lost): the one renamed alone or
    with nearly its text, or the one keeping its members' names: half of them, weighed
    with those it already had (`had`: what `now`'s file kept), so a class that took two
    methods in is not it; or two, where one more member told by its own text came with
    its tokens: `d` under `was`'s own name is one of the two, so that one larger member
    is then all that tells the class. Or, whatever stays behind: two more of its
    members, each told by its own text, left for `d`'s class under their names with
    their tokens (a class split in two); small ones vouch for nothing, any dict-like
    class has them."""
    scope, target = _scope_of(was), _scope_of(d)
    lost = left.defs if left is not None else ()
    theirs = {_bare(m): m.shape.exact for m in now.defs if _scope_of(m) == target}
    came = [
        r
        for r in lost
        if _scope_of(r) == scope
        and _bare(r) != _bare(was)
        and r.shape.exact
        and theirs.get(_bare(r)) == r.shape.exact
    ]
    big = [r for r in came if left is not None and not _small(r, left)]
    if len(big) >= _MIN_SHARED:
        return True
    if not _vacated(scope, before, lost):
        return False
    if _renamed_alone(scope, target, before, now) or _nearly_the_same(scope, target, before, now):
        return True
    old, kept = _layout(before)[0][scope], _layout(now)[0][target]
    own = _layout(had)[0][target] if had is not None else set()
    shared = len(old & kept)
    if shared < _MIN_SHARED:
        return False
    return shared / len(old | kept | own) >= _KEPT_MEMBERS or bool(big)


def _small(d: Definition, side: Side) -> bool:
    """`d` is under `_SMALL` tokens: its shape alone tells nothing."""
    return len(_TOKEN.findall(side.text(d))) < _SMALL


def _vacated(scope: str, before: Side, gone: Sequence[Definition]) -> bool:
    """No member of `scope` is left in `before`'s file: each is among `gone`. Its own
    name may stay, as an alias of the class it became."""
    left = {_unnumbered(r) for r in gone}
    names = {_unnumbered(d) for d in before.defs}
    return all(n in left for n in names if n.startswith(scope + "."))


def _nearly_the_same(scope: str, target: str, before: Side, now: Side) -> bool:
    """Whether `scope`'s own definition became `target`'s with a text nearly its own:
    the class or function renamed with a small edit, its members with it."""

    def only(side: Side, name: str) -> Definition | None:
        found = [d for d in side.defs if local_name(d.qualified_name, d.path) == name]
        return found[0] if len(found) == 1 else None

    old, new = only(before, scope), only(now, target)
    if old is None or new is None or _small(old, before):
        return False
    score = _similar(before.text(old), old, now.text(new), new, _NEAR)
    return score is not None and score >= _NEAR


def _same_shape(
    was: Definition,
    before: Side,
    arrived: list[tuple[Definition, Side]],
    rivals: list[Definition],
) -> Successor | None:
    """`was` renamed alone into one of `arrived`: the only one with its exact shape.
    Several of that shape, or one another removed definition had too, are uncertain and
    still `exact`: its tokens are there, so no edited definition is it. None when no
    such definition arrived."""
    shape, name = was.shape.exact, _bare(was)
    if not shape:
        return None
    same = [(d, side) for d, side in arrived if d.shape.exact == shape]
    rivals = [r for r in rivals if r.shape.exact == shape]
    # a removed definition and a new one of this shape under one name are each other's
    paired = ({_bare(d) for d, _ in same} & {_bare(r) for r in rivals}) - {name}
    same = [(d, side) for d, side in same if _bare(d) not in paired]
    rivals = [r for r in rivals if _bare(r) not in paired]
    if own := [(d, side) for d, side in same if _bare(d) == name]:
        # under its own name: only another removed definition of that name contests it
        same, rivals = own, [r for r in rivals if _bare(r) == name]
    if len(same) == 1 and not rivals:
        d, side = same[0]
        carried = _left_its_class(was, before, d, side)
        return Successor(d, exact=not carried, carried=carried)
    return Successor(None, exact=True, uncertain=True) if same else None


def _same_name(
    was: Definition,
    before: Side,
    arrived: list[tuple[Definition, Side]],
    rivals: list[tuple[Definition, Side]],
    stayed: list[tuple[Definition, Side]],
) -> Successor:
    """`was` edited as it moved to another scope: the only one of `arrived` with its
    bare name and a close text. Not when a removed namesake is close to that one as
    well, nor when a namesake that `stayed` is close to `was`: a name sibling classes
    share (`get`, `__call__`) has close texts under names that never moved, and one of
    those, which never inherits a link, may be what `was` became."""
    name, text = _bare(was), before.text(was)

    def like(found: list[tuple[Definition, Side]]) -> list[tuple[Definition, Side, float | None]]:
        return [(d, s, _similar(text, was, s.text(d), d)) for d, s in found if _bare(d) == name]

    scores = like(arrived)
    close = [(d, side) for d, side, score in scores if score is not None and score >= _CLOSE]
    unknown = any(score is None for _, _, score in scores)
    if len(close) == 1 and not unknown:
        d, side = close[0]
        contested = any(
            _bare(r) == name and _maybe_close(r, d, then, side) for r, then in rivals
        ) or any(score is None or score >= _CLOSE for _, _, score in like(stayed))
        if not contested:
            return Successor(d, carried=_left_its_class(was, before, d, side))
    return Successor(None, uncertain=bool(close) or unknown)


def _nearly(
    was: Definition,
    before: Side,
    arrived: list[tuple[Definition, Side]],
    rivals: list[tuple[Definition, Side]],
    stayed: list[tuple[Definition, Side]],
    least: float,
) -> Successor:
    """`was` renamed as it moved with a small edit: the only one of `arrived` whose text
    is `least` like its own or more (`_NEAR`; 1.0, token for token, for a small one,
    which a condition it did not have before or a call of its own name leaves without
    its shape). Not when another removed definition is as near to that one (the nearest
    is its predecessor: a function nested in `was` is the one a new function alike
    became), nor when a definition that `stayed` is as near to `was`: its text may have
    gone under that name, which never inherits a link. A class is weighed with classes
    only, a function with functions: a class of one method reads as its method does. Of
    two near ones, the one that holds the other is near by what it holds."""
    text, classy = before.text(was), was.kind in _CLASS_KINDS

    def alike(found: list[tuple[Definition, Side]]) -> list[tuple[Definition, Side]]:
        return [(d, side) for d, side in found if (d.kind in _CLASS_KINDS) == classy]

    scores = [(d, side, _similar(text, was, side.text(d), d, least)) for d, side in alike(arrived)]
    near = [(d, side, score) for d, side, score in scores if score is None or score >= least]
    near = [(d, side, score) for d, side, score in near if not _holds_one(d, side, near)]
    if len(near) != 1:
        return Successor(None, uncertain=bool(near))
    d, side, score = near[0]
    if score is None:  # too long to compare: it may be it
        return Successor(None, uncertain=True)
    there, floor = side.text(d), score

    def as_near(other: float | None) -> bool:
        return other is None or other >= floor

    if any(as_near(_similar(then.text(r), r, there, d, least)) for r, then in alike(rivals)) or any(
        as_near(_similar(text, was, kept.text(k), k, least)) for k, kept in alike(stayed)
    ):
        return Successor(None, uncertain=True)
    return Successor(d, carried=_left_its_class(was, before, d, side))


def _holds_one(
    d: Definition, side: Side, others: Sequence[tuple[Definition, Side, float | None]]
) -> bool:
    """`d` holds one of `others` in its lines: a definition nested in it."""
    return any(
        e is not d
        and at.path == side.path
        and d.start_line <= e.start_line
        and e.end_line <= d.end_line
        for e, at, _ in others
    )


def _left_its_class(was: Definition, before: Side, d: Definition, now: Side) -> bool:
    """`d` is not among what surrounded `was`: one of them is a member, and `was`'s class
    is not `d`'s with nothing but its name changed."""
    scope, target = _scope_of(was), _scope_of(d)
    if not scope and not target:
        return False
    return not (scope and target and _renamed_alone(scope, target, before, now))


def _bare(d: Definition) -> str:
    """`d`'s own name, the index's ordinal dropped."""
    return unnumbered(bare_name(d.qualified_name))


def _renamed_alone(scope: str, target: str, before: Side, now: Side) -> bool:
    """Whether class `scope` became `target` with nothing but its name changed: the
    same rename shape."""

    def shape(side: Side, name: str) -> str:
        found = [d.shape.exact for d in side.defs if local_name(d.qualified_name, d.path) == name]
        return found[0] if len(found) == 1 else ""

    old = shape(before, scope)
    return bool(old) and old == shape(now, target)


def _across_renamed_class(
    was: Definition, rivals: list[Definition], members: list[Definition]
) -> tuple[Definition | None, list[Definition], list[Definition]]:
    """`was`'s namesake in the renamed class, if any; and the rivals and candidates with
    the members carried there under their own names taken out of both."""
    by_name = {bare_name(d.qualified_name): d for d in members}
    namesake = by_name.get(bare_name(was.qualified_name))
    carried = by_name.keys() & {bare_name(r.qualified_name) for r in rivals}
    rivals = [r for r in rivals if bare_name(r.qualified_name) not in carried]
    members = [d for d in members if bare_name(d.qualified_name) not in carried]
    return namesake, rivals, members


def _removed(before: Side, now: Side) -> list[Definition]:
    """The definitions of `before` whose name is gone from `now`."""
    left = {_unnumbered(d) for d in now.defs}
    return [d for d in before.defs if _unnumbered(d) not in left]


def close_to(was: Definition, d: Definition, before: Side, now: Side) -> bool | None:
    """`d` is close enough to `was`'s old text to be it edited, under a related name if
    `was` is small; None when the two are too long to compare: maybe."""
    score = _similar(before.text(was), was, now.text(d), d)
    if score is None:
        return None
    return score >= _CLOSE and _related(was, d, before)


def _maybe_close(was: Definition, d: Definition, before: Side, now: Side) -> bool:
    """`d` is close to `was`, or too long to tell."""
    return close_to(was, d, before, now) is not False


def _none_close(was: Definition, new: list[Definition], before: Side, now: Side) -> bool:
    """No declaration of the names in `new` has a text close to `was`'s or too long to
    compare. By the text alone: an unrelated name withholds a successor (`_related`), it
    does not rule one out. Every declaration: a name's first may be a stub."""
    names = {_unnumbered(d) for d in new}
    old = before.text(was)
    scores = (_similar(old, was, now.text(d), d) for d in now.defs if _unnumbered(d) in names)
    return all(score is not None and score < _CLOSE for score in scores)


def _related(was: Definition, d: Definition, before: Side) -> bool:
    """Two small definitions look alike by their shape alone: `d` may be `was` only under
    a related name (`_kin`). A larger one is judged by its text."""
    return not _small(was, before) or _kin(was, d)


def _unnumbered(d: Definition) -> str:
    """`d`'s name inside its module, the index's ordinal dropped (`load_rows#2` is one
    candidate with `load_rows`)."""
    return unnumbered(local_name(d.qualified_name, d.path))


def _names(side: Side) -> set[str]:
    return {local_name(d.qualified_name, d.path) for d in side.defs}


def _layout(side: Side) -> tuple[dict[str, set[str]], set[str]]:
    """`side`'s scopes -> the bare names of their members (not Rust's `impl` block, which
    every struct has), and the scopes that are classes: declared with a class kind,
    implemented (`impl Reader`), or with a member named after them (a constructor
    defined out of line)."""
    members: dict[str, set[str]] = defaultdict(set)
    classes = set()
    for d in side.defs:
        scope, name = _scope_of(d), bare_name(d.qualified_name)
        if d.kind == "impl":
            classes.add(scope)
        else:
            members[scope].add(name)
        if d.kind in _CLASS_KINDS:
            classes.add(local_name(d.qualified_name, d.path))
        if name == scope.rpartition(".")[2]:
            classes.add(scope)
    return members, classes


def _renamed_scope(scope: str, before: Side, now: Side) -> tuple[str, bool]:
    """(what `scope` became in `now`, whether that is unsure): the one new class keeping
    most of its members, else `scope`; a scope not shown to be a class is never followed."""
    was, was_classes = _layout(before)
    members, classes = _layout(now)
    old = was[scope]
    news = (classes if scope in was_classes else set(members)) - {_scope_of(d) for d in before.defs}
    kept = []
    for s in news & set(members):
        shared = len(old & members[s])
        if shared >= _MIN_SHARED and shared / len(old | members[s]) >= _KEPT_MEMBERS:
            kept.append(s)
    if len(kept) == 1 and scope in was_classes:
        return kept[0], False
    if not kept and len(old) < _MIN_SHARED:
        # too small to share members: a class with the same members, unchanged, may be it
        texts = _member_shapes(before, scope)
        return scope, any(
            texts == _member_shapes(now, s) and _renamed_alone(scope, s, before, now)
            for s in news & set(members)
            if texts
        )
    return scope, bool(kept)


def _member_shapes(side: Side, scope: str) -> dict[str, str]:
    """The rename shapes of `scope`'s members by bare name; empty when any has none."""
    shapes = {
        bare_name(d.qualified_name): d.shape.exact
        for d in side.defs
        if _scope_of(d) == scope and d.kind != "impl"
    }
    return shapes if all(shapes.values()) else {}


def _loose(was: Definition, d: Definition) -> bool:
    loose = (d.shape.calls, was.shape.calls), (d.shape.reads, was.shape.reads)
    return any(x and x == y for x, y in loose)


def _tokens(text: str, name: str) -> list[str]:
    return ["_" if t == name else t for t in _TOKEN.findall(text)]


def _similar(a: str, was: Definition, b: str, d: Definition, floor: float = _CLOSE) -> float | None:
    """How close two definitions' texts are, names blanked (0..1), 0 when the cheap
    bounds show them under `floor`; None when they are too long to compare within the
    bound."""
    left, right = _tokens(a, bare_name(was.name)), _tokens(b, bare_name(d.name))
    if max(len(left), len(right)) > _MAX_TOKENS:
        left = [" ".join(_tokens(x, bare_name(was.name))) for x in a.splitlines() if x.strip()]
        right = [" ".join(_tokens(x, bare_name(d.name))) for x in b.splitlines() if x.strip()]
        if max(len(left), len(right)) > _MAX_LINES:
            # too long to compare, unless their sizes alone rule it out
            sizes = 2 * min(len(left), len(right)) / (len(left) + len(right))
            return None if sizes >= floor else 0.0
    m = SequenceMatcher(None, left, right, autojunk=False)
    # the cheap upper bounds first: most candidates are nowhere near
    if m.real_quick_ratio() < floor or m.quick_ratio() < floor:
        return 0.0
    return m.ratio()


def _kin(was: Definition, d: Definition) -> bool:
    """The new name grows the old one, bumps its `v` version or keeps a word of it past
    the words both begin with (`fetch_rows` -> `load_rows`, not -> `fetch_users`)."""
    a, b = _words(was.name), _words(d.name)
    if not a or not b:
        return False
    short, long = sorted((a, b), key=len)
    if long[: len(short)] == short and not all(w.isdigit() for w in long[len(short) :]):
        return True  # grown by a word, not by a width alone (`sha` -> `sha256` is a sibling)
    if _unversioned(a) == _unversioned(b):
        return True
    lead = 0  # the words both names begin with say nothing: `test_get_` is not a kinship
    while lead < min(len(a), len(b)) and a[lead] == b[lead]:
        lead += 1
    # a shared number is a width or a version, not a kinship (`sha256` -> `blake256`)
    return any(len(w) >= 3 and not w.isdigit() for w in set(a[lead:]) & set(b[lead:]))


def _words(name: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(bare_name(name))]


def _unversioned(words: list[str]) -> list[str]:
    """`words` without a trailing version, `v` and a number (a bare number is a width or
    a sibling: `toInt32`, `sha256`)."""
    if len(words) > 2 and words[-2] == "v" and words[-1].isdigit():
        return words[:-2]
    return words


def _in_place(was: Definition, d: Definition, before: Side, now: Side) -> bool:
    """`d` sits where `was` did among the definitions that stayed: one of its
    neighbours there is the same."""
    stayed = _names(before) & _names(now)
    a = _neighbours(local_name(was.qualified_name, was.path), before, stayed)
    b = _neighbours(local_name(d.qualified_name, d.path), now, stayed)
    return any(x is not None and x == y for x, y in zip(a, b, strict=True)) or a == b


def _neighbours(name: str, side: Side, stayed: set[str]) -> tuple[str | None, str | None]:
    order = [
        n
        for n in dict.fromkeys(
            local_name(d.qualified_name, d.path)
            for d in sorted(side.defs, key=lambda d: d.start_line)
        )
        if n in stayed or n == name
    ]
    i = order.index(name)
    return (order[i - 1] if i else None), (order[i + 1] if i + 1 < len(order) else None)
