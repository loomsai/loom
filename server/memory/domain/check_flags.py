"""The words of a meeting decision to check against the recording: numbers, names,
glossary terms and words close to a glossary term (R-T13).

Speech recognition mishears names and numbers two to three times as often as other words,
and a model that corrects a transcript breaks passages that were right, so the marks are
deterministic and change nothing: the text, the ranking and the decision's state stay as
they are, and a person checks the marked words against the recording. A confirm or an
edit reviews them (`CheckFlagOut.reviewed`); agent text prints a `Check …` line for each
text no person reviewed (`check_lines`). Pure: no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Final, NamedTuple, Protocol

from server.memory.domain.graph_quality import canonical_entity_text
from server.memory.domain.lineage import FLAGS_MAX, CheckFlag, Quote

# The decision fields flags are found in, in the order a flag is kept under the cap; a
# quote's words come last, since the outcome usually repeats them.
FIELDS_ORDER: Final = ("outcome", "scenario", "reasoning", "alternatives", "quote")
# Kept first under the cap: numbers and names are what speech recognition mishears most and
# what a wrong decision turns on; a near-term spelling comes next; an exact glossary term last.
CATEGORY_ORDER: Final = ("number", "name", "term_near", "term")
# A word that is a term plus one of these (or a term ending in "e" without it plus one of the
# second set) is that term, inflected: never a near-term flag.
INFLECTIONS: Final = ("s", "es", "ed", "d", "ing", "er", "ers", "'s", "ly")
E_DROP_INFLECTIONS: Final = ("ing", "ed", "er", "ers", "es", "ion", "ions")
# The entity types whose names a flag marks (the namespace's entity graph).
NAME_TYPES: Final = frozenset({"person", "organization", "organisation", "location", "place"})

# Function words: never a near-term flag, and a speaker's name token that is one (Will,
# May, Bill) is a name only where it is written capitalised.
_STOP: Final = frozenset(
    """a an and are as at be been both but by can could did do does each for from get go got
    had has have he her here him his how i if in into is it its just know let like long make
    many may me more most much my new no not now of old on one only or other our out over
    say see she should so some such take than that the their them then there these they this
    those through time to too two under until up us use very want was way we well were what
    when where which while who will with would you your""".split()
)
_MONTH: Final = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
)
_DAY: Final = r"\d{1,2}(?:st|nd|rd|th)?"
_DATE: Final = (
    rf"\d{{4}}-\d{{2}}-\d{{2}}|{_DAY} {_MONTH}(?: \d{{4}})?|{_MONTH} {_DAY}(?:,? \d{{4}})?"
)
_TIME: Final = r"\d{1,2}:\d{2}(?: ?(?i:[ap]\.?m\.?))?|\d{1,2} ?(?i:[ap]\.?m\.?)"
_CODE: Final = r"(?:USD|EUR|GBP|JPY)"
_UNIT: Final = (
    r"(?:%|(?:k|K|m|M|bn)(?![^\W_])|[ ]?(?:MB|GB|ms|min|s|h)(?![^\W_])"
    r"|[ ](?:days?|weeks?|months?|years?)(?![^\W_]))"
)
_AMOUNT: Final = (
    rf"(?:[$€£¥] ?|{_CODE} ?)?(?:\d[\d,.]*\d|\d)(?: (?i:hundred|thousand|million|billion))?"
    rf"{_UNIT}?(?: ?{_CODE}(?![^\W_]))?"
)
_RANGE: Final = rf"{_AMOUNT}(?: ?[–-] ?{_AMOUNT}| to {_AMOUNT})?"
_NUMBER_WORD: Final = (
    r"(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen"
    r"|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty"
    r"|seventy|eighty|ninety|hundred|thousand|million|billion|dozen|half|quarter)"
)
_WORDS: Final = rf"(?i:{_NUMBER_WORD}(?:[ -]+(?:and )?{_NUMBER_WORD})*)"
# A date, a time, an amount or a range with its currency and unit, or a run of number words;
# never part of a longer word ("Q3", "3x").
_NUMBER: Final = re.compile(rf"(?<![^\W_])(?:{_DATE}|{_TIME}|{_RANGE}|{_WORDS})(?![^\W_])")
# A run of capitalised words on one line ("Ana Ruiz", "Russia").
_CAPITALISED: Final = re.compile(r"[A-Z][\w'-]+(?:[ \t]+[A-Z][\w'-]+)*")
_WORD: Final = re.compile(r"[^\W\d_]+")
_RUN_WORD: Final = re.compile(r"\S+")
# Words of a generic speaker label ("Speaker 1", "Unknown speaker"): never a name. A label
# whose words of two or more letters are all of these names nobody (`_generic_label`).
_GENERIC_LABEL_WORDS: Final = frozenset({"speaker", "unknown", "guest", "host", "participant"})
# A sentence ends at one of these; the next word starts one.
_SENTENCE_END: Final = (".", "!", "?", "\n")
# A quote's leading speaker label (`Ben: `), skipped when it names a speaker.
_LABEL: Final = re.compile(r"\s*([^:\n]{1,80}):\s")
_OSA_CAP: Final = 3  # not a setting: which words match a term follows from it
# Words of a flag's category, as a check line names them; a category this build does not
# know (a later build's) reads as _OTHER_WORD.
_CATEGORY_WORDS: Final = {"number": "number", "name": "name", "term": "term", "term_near": "term"}
_OTHER_WORD: Final = "word"
# How every check line starts, whatever its flag's category: a cut that keeps a decision
# with its check lines matches it (`context_layout.item_safe_cut`).
CHECK_LINE_START: Final = (
    f"Check the (?:{'|'.join(sorted({*_CATEGORY_WORDS.values(), _OTHER_WORD}))}) "
)


class _Text(NamedTuple):
    """One text a flag can be in: a decision field, or a quote with its index."""

    field: str
    quote_index: int | None
    text: str
    start: int  # where its words start: after a quote's speaker label


class _Speakers(NamedTuple):
    """The speaker labels and participant names as flags read them."""

    names: re.Pattern[str] | None  # each name and its words
    generic: re.Pattern[str] | None  # each label that names nobody ("Speaker 2")


class _Span(NamedTuple):
    category: str
    start: int
    end: int
    suggestion: str = ""


def check_flags(
    fields: Mapping[str, str],
    quotes: Sequence[Quote],
    *,
    speakers: Sequence[str],
    entities: Iterable[str],
    terms: Sequence[str],
) -> list[CheckFlag]:
    """Deterministic marks on a meeting decision's text to check against the recording.
    `fields`: outcome, reasoning, scenario and alternatives (newline-joined). `quotes`:
    outcome first; a leading "<speaker>: " is skipped. `speakers`: speaker labels and
    participant names. `entities`: canonical texts (`canonical_entity_text`) of the
    person, organisation, location and place entities among the candidates
    (`entity_candidates`). `terms`: glossary terms and aliases, as written. At most
    FLAGS_MAX, one per (category, folded text), by CATEGORY_ORDER, then FIELDS_ORDER,
    then position. A flag's time is its quote's turn, else the outcome quote's."""
    entity_set = frozenset(entities)
    people = _speaker_patterns(tuple(sorted({s.strip() for s in speakers if s.strip()})))
    term_pattern, near = _glossary(tuple(dict.fromkeys(t.strip() for t in terms if t.strip())))
    # A word's near term, once per word: a decision's words repeat.
    suggested: dict[str, str] = {}
    found: list[tuple[tuple[int, int, int, int], _Text, _Span]] = []
    for t in _texts(fields, quotes, speakers):
        labels = _matches(people.generic, t)
        spans = [
            *_numbers(t),
            *_names(t, people.names, entity_set),
            *_near_terms(t, near, suggested),
            *_terms(t, term_pattern),
        ]
        for s in spans:
            # A generic label's words name nobody and say no number: "2" in "Speaker 2".
            if any(s.start < end and start < s.end for start, end in labels):
                continue
            rank = (
                CATEGORY_ORDER.index(s.category),
                FIELDS_ORDER.index(t.field),
                t.quote_index or 0,
                s.start,
            )
            found.append((rank, t, s))
    found.sort(key=lambda item: item[0])
    seen: set[tuple[str, str]] = set()
    out: list[CheckFlag] = []
    for _rank, t, s in found:
        text = t.text[s.start : s.end]
        key = (s.category, fold(text))
        if key in seen:
            continue
        seen.add(key)
        out.append(_flag(t, s, text, quotes))
        if len(out) == FLAGS_MAX:
            break
    return out


def entity_candidates(fields: Mapping[str, str], quotes: Sequence[Quote]) -> list[str]:
    """The canonical texts the entity graph is asked about for these fields and quotes:
    each capitalised run of words, whole and word by word, as `check_flags` matches it."""
    out: dict[str, None] = {}
    texts = [*(fields.get(f, "") for f in FIELDS_ORDER if f != "quote"), *(q.text for q in quotes)]
    for text in texts:
        for m in _CAPITALISED.finditer(text):
            for part in (m.group(), *m.group().split()):
                if canonical := canonical_entity_text(part):
                    out[canonical] = None
    return list(out)


def fold(text: str) -> str:
    """A flag's text as flags are told apart: whitespace runs as one space, case-folded."""
    return " ".join(text.split()).casefold()


class FlagWords(Protocol):
    """What a check line reads of a flag: the stored CheckFlag and the served CheckFlagOut
    both have it, so the domain imports no wire model."""

    @property
    def category(self) -> str: ...
    @property
    def text(self) -> str: ...
    @property
    def suggestion(self) -> str: ...


@dataclass(frozen=True, slots=True)
class _Words:
    category: str
    text: str
    suggestion: str


def check_line(flags_of_text: Sequence[FlagWords], at: str) -> str:
    """One agent line for the open flags of one text: "Check the number 18 at <at>"; a
    name or term with a near-term flag on the same text reads ", it may be <suggestion>",
    and a lone near-term flag reads "term". No "at" clause when `at` is ''. `at` is the
    first flag's served `offset_text`, built from its own quote's recording file, so no
    offset is formatted here."""
    lead = next((f for f in flags_of_text if f.category != "term_near"), flags_of_text[0])
    word = _CATEGORY_WORDS.get(lead.category, _OTHER_WORD)
    line = f"Check the {word} {' '.join(lead.text.split())}"
    if at:
        line += f" at {at}"
    near = next((f.suggestion for f in flags_of_text if f.category == "term_near"), "")
    if near.strip():
        line += f", it may be {' '.join(near.split())}"
    return line


def check_lines(flags: Iterable[Any]) -> list[str]:
    """One `check_line` per text of the open flags among `flags` (served CheckFlagOut
    models, or their JSON objects), in the flags' order: a flag a confirm or an edit
    reviewed prints none."""
    groups: dict[str, list[_Words]] = {}
    ats: dict[str, str] = {}
    for f in flags:
        if _get(f, "reviewed"):
            continue
        words = _Words(
            str(_get(f, "category") or ""),
            str(_get(f, "text") or ""),
            str(_get(f, "suggestion") or ""),
        )
        key = fold(words.text)
        ats.setdefault(key, str(_get(f, "offset_text") or ""))
        groups.setdefault(key, []).append(words)
    return [check_line(group, ats[key]) for key, group in groups.items()]


def _get(flag: Any, name: str) -> Any:
    return flag.get(name) if isinstance(flag, Mapping) else getattr(flag, name, None)


def _texts(
    fields: Mapping[str, str], quotes: Sequence[Quote], speakers: Sequence[str]
) -> list[_Text]:
    """Every text flags are found in: the fields, then each quote past its speaker label."""
    out = [_Text(f, None, fields.get(f) or "", 0) for f in FIELDS_ORDER if f != "quote"]
    labels = {fold(s) for s in speakers}
    for i, q in enumerate(quotes):
        m = _LABEL.match(q.text)
        label = fold(m.group(1)) if m is not None else ""
        named = m is not None and bool(label) and (label in labels or label == fold(q.speaker))
        out.append(_Text("quote", i, q.text, m.end() if m is not None and named else 0))
    return out


def _flag(t: _Text, s: _Span, text: str, quotes: Sequence[Quote]) -> CheckFlag:
    """The stored flag of a span, timed by its quote's turn, else the outcome quote's."""
    if t.quote_index is not None and t.quote_index < len(quotes):
        timed: Quote | None = quotes[t.quote_index]
    else:
        timed = quotes[0] if quotes else None
    return CheckFlag(
        category=s.category,
        text=text,
        field=t.field,
        quote_index=t.quote_index,
        char_start=s.start,
        char_end=s.end,
        offset_ms=timed.offset_start_ms if timed else None,
        said_at=timed.said_at if timed else None,
        suggestion=s.suggestion,
    )


def _matches(pattern: re.Pattern[str] | None, t: _Text) -> list[tuple[int, int]]:
    """Where `pattern` matches the text's words."""
    return [m.span() for m in pattern.finditer(t.text, t.start)] if pattern else []


def _numbers(t: _Text) -> list[_Span]:
    """Digits with their currency, unit or range, dates, times and number words. A lone
    "one" is left out: in speech it is mostly a pronoun ("the in-process one")."""
    return [
        _Span("number", m.start(), m.end())
        for m in _NUMBER.finditer(t.text, t.start)
        if fold(m.group()) != "one"
    ]


def _names(t: _Text, speakers: re.Pattern[str] | None, entities: frozenset[str]) -> list[_Span]:
    """A speaker's or participant's name or one of its words; a capitalised run the
    entity graph types as a person, organisation, location or place (whole, else word by
    word); a run of two or more capitalised words not at a sentence's start. Of
    overlapping names the longer is kept."""
    spans: list[tuple[int, int]] = []
    if speakers is not None:
        for m in speakers.finditer(t.text, t.start):
            word = m.group()
            if fold(word) not in _STOP or word[0].isupper():
                spans.append(m.span())
    for m in _CAPITALISED.finditer(t.text, t.start):
        start, end = m.start(), _name_end(m.group(), m.start())
        words = [
            (start + w.start(), start + w.end()) for w in _RUN_WORD.finditer(t.text[start:end])
        ]
        if canonical_entity_text(t.text[start:end]) in entities:
            spans.append((start, end))
        else:
            spans.extend(w for w in words if canonical_entity_text(t.text[w[0] : w[1]]) in entities)
        # A run at a sentence's start counts from its second word.
        if _sentence_start(t.text, t.start, start):
            words = words[1:]
        if len(words) >= 2:
            spans.append((words[0][0], end))
    return [_Span("name", s, e) for s, e in _longest(spans)]


def _name_end(run: str, start: int) -> int:
    """The end of a capitalised run without a possessive or a trailing mark."""
    trimmed = run.removesuffix("'s").removesuffix("’s").rstrip("'-")
    return start + len(trimmed)


def _sentence_start(text: str, scan_start: int, at: int) -> bool:
    before = text[scan_start:at].rstrip(" \t")
    return not before or before.endswith(_SENTENCE_END)


def _longest(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The spans no longer one overlaps, by start."""
    kept: list[tuple[int, int]] = []
    for s, e in sorted(spans, key=lambda span: (span[0] - span[1], span[0])):
        if all(e <= ks or s >= ke for ks, ke in kept):
            kept.append((s, e))
    return sorted(kept)


def _terms(t: _Text, pattern: re.Pattern[str] | None) -> list[_Span]:
    """Each glossary term or alias the text holds, a multi-word one as a phrase."""
    if pattern is None:
        return []
    return [_Span("term", m.start(), m.end()) for m in pattern.finditer(t.text, t.start)]


class _Near(NamedTuple):
    """The glossary as near-term matching reads it."""

    folded: frozenset[str]  # every single-word term, case-folded
    # (first letter, length) -> (glossary position, folded, written, its letters) of each
    # single-word term of four or more letters: a word is measured against the terms of
    # its first letter and a length _OSA_CAP or fewer letters from its own, the only ones
    # in reach.
    by_shape: Mapping[tuple[str, int], tuple[tuple[int, str, str, frozenset[str]], ...]]


def _near_terms(t: _Text, near: _Near, suggested: dict[str, str]) -> list[_Span]:
    """Each word close to a single-word term of four or more letters but not that term or
    an inflection of it (`_near_term`), suggesting the term as written. `suggested`
    holds each word's answer, folded, across the decision's texts."""
    out = []
    for m in _WORD.finditer(t.text, t.start):
        w = m.group().casefold()
        if w not in suggested:
            suggested[w] = _near_term(w, near)
        if suggestion := suggested[w]:
            out.append(_Span("term_near", m.start(), m.end(), suggestion))
    return out


def _near_term(w: str, near: _Near) -> str:
    """The term the folded word `w` may be a mishearing of, as written, or ''. A word of
    three or more letters that is no stop word, no term and no inflection of a term with
    its first letter (`inflected`, either way round) is close to a term `t` of four or
    more letters with its first letter when their distance (`_osa`) is at most
    max(1, len(t) // 4), or when they share a prefix of three letters, differ in length
    by two at most and are at most three apart; of the close terms, the glossary's first.
    A limit past _OSA_CAP, where `_osa` stops counting, is _OSA_CAP: a term of 16 or more
    letters is close at three edits, never four."""
    if len(w) < 3 or w in _STOP or w in near.folded or _inflects(w, near.folded):
        return ""
    letters = frozenset(w)
    reach = range(len(w) - _OSA_CAP, len(w) + _OSA_CAP + 1)
    for _position, t, written, t_letters in sorted(
        term for n in reach for term in near.by_shape.get((w[0], n), ())
    ):
        if w[:3] == t[:3] and abs(len(w) - len(t)) <= 2:
            cap = _OSA_CAP
        else:
            cap = min(max(1, len(t) // 4), _OSA_CAP)
        # Each edit adds or removes two letters at most among those one word holds and the
        # other lacks: a cheap bound that leaves most terms unmeasured.
        if len(letters ^ t_letters) <= 2 * cap and _osa(w, t, cap) <= cap:
            return written
    return ""


def _inflects(w: str, folded: frozenset[str]) -> bool:
    """Whether a term with `w`'s first letter is `w` inflected or `w` is that term
    inflected (`inflected`): only the words one inflection from `w` are looked up."""
    one_off = {
        *(w + s for s in INFLECTIONS),
        *(w.removesuffix(s) for s in INFLECTIONS),
        *(w[:-1] + s for s in E_DROP_INFLECTIONS),
        *(w.removesuffix(s) + "e" for s in E_DROP_INFLECTIONS),
    }
    return any(
        t in folded and t[:1] == w[:1] and (inflected(w, t) or inflected(t, w)) for t in one_off
    )


def inflected(a: str, b: str) -> bool:
    """`a` is `b` inflected: `b` plus one of INFLECTIONS, or `b` ending in "e" without it
    plus one of E_DROP_INFLECTIONS ("caching", "cached", "caches" are "cache")."""
    if a.startswith(b) and a[len(b) :] in INFLECTIONS:
        return True
    stem = b[:-1]
    return b.endswith("e") and a.startswith(stem) and a[len(stem) :] in E_DROP_INFLECTIONS


def _osa(a: str, b: str, cap: int) -> int:
    """The optimal string alignment distance of `a` and `b` (an adjacent swap costs one),
    or cap + 1 once it is past `cap`. Only the cells within `cap` of the diagonal are
    counted: an alignment through any other is past it."""
    past = cap + 1
    if abs(len(a) - len(b)) > cap:
        return past
    before: list[int] = []
    prev = [min(j, past) for j in range(len(b) + 1)]
    for i in range(1, len(a) + 1):
        cur = [min(i, past)] + [past] * len(b)
        for j in range(max(1, i - cap), min(len(b), i + cap) + 1):
            d = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d = min(d, before[j - 2] + 1)
            cur[j] = min(d, past)
        if min(cur) == past:
            return past
        before, prev = prev, cur
    return prev[-1]


@lru_cache(maxsize=16)
def _speaker_patterns(speakers: tuple[str, ...]) -> _Speakers:
    """`names`: each speaker label and participant name that names somebody, and each of
    its words of two or more letters that is no generic label word, a full name winning
    over its words. `generic`: each label that names nobody (`_generic_label`). A run's
    documents share their speakers, so both are built once per run."""
    generic = [s for s in speakers if _generic_label(s)]
    named = [s for s in speakers if not _generic_label(s)]
    words = (
        w
        for s in named
        for w in _WORD.findall(s)
        if len(w) >= 2 and w.casefold() not in _GENERIC_LABEL_WORDS
    )
    return _Speakers(_phrase_pattern({*named, *words}), _phrase_pattern(generic))


def _generic_label(label: str) -> bool:
    """A label that names nobody: its words of two or more letters are all generic label
    words ("Speaker 2", "Speaker A", "Unknown speaker", "SPEAKER_00")."""
    words = [w for w in _WORD.findall(label) if len(w) >= 2]
    return bool(words) and all(w.casefold() in _GENERIC_LABEL_WORDS for w in words)


def _phrase_pattern(phrases: Iterable[str]) -> re.Pattern[str] | None:
    """Each phrase as whole words in any case, its spaces matching any run of spaces or
    tabs; the longest first, so a phrase wins over a shorter one it starts with."""
    alternatives = "|".join(
        r"[ \t]+".join(map(re.escape, p.split())) for p in sorted(phrases, key=len, reverse=True)
    )
    if not alternatives:
        return None
    return re.compile(rf"(?<![\w])(?:{alternatives})(?![\w])", re.IGNORECASE)


@lru_cache(maxsize=16)
def _glossary(terms: tuple[str, ...]) -> tuple[re.Pattern[str] | None, _Near]:
    """The glossary's exact-term pattern (whole words, any case, the longest first) and
    its near-term buckets: built once per run, whose decisions share it."""
    single = [(t.casefold(), t) for t in terms if " " not in t and t.isalpha()]
    by_shape: dict[tuple[str, int], list[tuple[int, str, str, frozenset[str]]]] = {}
    for position, (folded, written) in enumerate(single):
        if len(folded) >= 4:
            term = (position, folded, written, frozenset(folded))
            by_shape.setdefault((folded[0], len(folded)), []).append(term)
    near = _Near(frozenset(f for f, _w in single), {k: tuple(v) for k, v in by_shape.items()})
    return _phrase_pattern(terms), near


__all__ = [
    "CATEGORY_ORDER",
    "CHECK_LINE_START",
    "E_DROP_INFLECTIONS",
    "FIELDS_ORDER",
    "INFLECTIONS",
    "NAME_TYPES",
    "FlagWords",
    "check_flags",
    "check_line",
    "check_lines",
    "entity_candidates",
    "fold",
    "inflected",
]
