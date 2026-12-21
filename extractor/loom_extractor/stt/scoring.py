"""Transcript scoring against a reference: word errors, the words the two share in
order (the startup check), and the qualification measures `bench/transcriber.py`
writes into a profile's record: speaker-attributed word errors, diarization error
and word start errors. Pure."""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from operator import itemgetter
from typing import NamedTuple

import numpy as np

from loom_extractor.stt.transcript import normalize

_start, _index = itemgetter(0), itemgetter(1)


class Segment(NamedTuple):
    """A stretch of one speaker's speech, in seconds."""

    speaker: str
    start: float
    end: float


class Word(NamedTuple):
    text: str
    start: float | None  # None: the transcript gives the word no time


def words(text: str) -> list[str]:
    """`text`'s words as compared: normalized, empty ones (punctuation) left out."""
    return [w for w in (normalize(t) for t in text.split()) if w]


def _table(ref: Sequence[str], hyp: Sequence[str]) -> list[list[int]]:
    """The edit-distance table: cell [i][j] costs ref[:i] into hyp[:j]."""
    table = [list(range(len(hyp) + 1))]
    for i, r in enumerate(ref, 1):
        row = [i]
        for j, h in enumerate(hyp, 1):
            row.append(min(table[i - 1][j] + 1, row[j - 1] + 1, table[i - 1][j - 1] + (r != h)))
        table.append(row)
    return table


def edits(ref: Sequence[str], hyp: Sequence[str]) -> int:
    """The substitutions, deletions and insertions that turn `ref` into `hyp`. The edit
    table is kept one row at a time, each row a few vector operations, so an hour of
    speech against its transcript needs neither the whole table nor a Python loop
    over its cells."""
    if not ref or not hyp:
        return len(ref) + len(hyp)
    ids: dict[str, int] = {}
    hyp_ids = np.array([ids.setdefault(w, len(ids)) for w in hyp])
    cols = np.arange(len(hyp) + 1)
    row = cols.copy()
    best = np.empty_like(row)
    for i, word in enumerate(ref, 1):
        best[0] = i
        # A substitution or a match from the diagonal, a deletion from above.
        np.minimum(row[:-1] + (hyp_ids != ids.get(word, -1)), row[1:] + 1, out=best[1:])
        # An insertion from the left: row[j] = min over k <= j of best[k] + (j - k).
        row = np.minimum.accumulate(best - cols) + cols
    return int(row[-1])


def word_errors(ref: Sequence[str], hyp: Sequence[str]) -> float:
    """Substitutions, deletions and insertions over the reference's words."""
    if not ref:
        return float(bool(hyp))
    return edits(ref, hyp) / len(ref)


def matched(ref: Sequence[str], hyp: Sequence[str]) -> list[tuple[int, int]]:
    """(reference index, hypothesis index) of each word the best alignment keeps."""
    table = _table(ref, hyp)
    pairs = []
    i, j = len(ref), len(hyp)
    while i and j:
        if ref[i - 1] == hyp[j - 1] and table[i][j] == table[i - 1][j - 1]:
            pairs.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        elif table[i][j] == table[i - 1][j - 1] + 1:
            i, j = i - 1, j - 1
        elif table[i][j] == table[i - 1][j] + 1:
            i -= 1
        else:
            j -= 1
    return pairs[::-1]


def assignment(cost: Sequence[Sequence[float]]) -> list[int]:
    """The column of each row in the one-to-one pairing of a square cost matrix's rows
    and columns with the least total cost: the Hungarian method with row and column
    potentials, O(n^3)."""
    n = len(cost)
    if any(len(row) != n for row in cost):
        raise ValueError("the cost matrix must be square")
    u = [0.0] * (n + 1)  # the row potentials, 1-based
    v = [0.0] * (n + 1)  # the column potentials; column 0 is the free one
    owner = [0] * (n + 1)  # owner[j]: the row paired with column j, 0 for none
    for row in range(1, n + 1):
        owner[0] = row
        slack = [math.inf] * (n + 1)
        came_from = [0] * (n + 1)
        used = [False] * (n + 1)
        col = 0
        while owner[col]:  # grow the alternating tree until it reaches a free column
            used[col] = True
            i, delta, nearest = owner[col], math.inf, 0
            for j in range(1, n + 1):
                if not used[j]:
                    reduced = cost[i - 1][j - 1] - u[i] - v[j]
                    if reduced < slack[j]:
                        slack[j], came_from[j] = reduced, col
                    if slack[j] < delta:
                        delta, nearest = slack[j], j
            for j in range(n + 1):
                if used[j]:
                    u[owner[j]] += delta
                    v[j] -= delta
                else:
                    slack[j] -= delta
            col = nearest
        while col:  # flip the path back to the root
            owner[col] = owner[came_from[col]]
            col = came_from[col]
    pairing = [0] * n
    for j in range(1, n + 1):
        pairing[owner[j] - 1] = j - 1
    return pairing


def cp_word_errors(ref: Mapping[str, Sequence[str]], hyp: Mapping[str, Sequence[str]]) -> int:
    """Speaker-attributed word errors: each reference speaker's words against one
    hypothesis speaker's, under the pairing of speakers with the fewest errors in all.
    The side with fewer speakers is padded with empty ones, so a speaker left unpaired
    counts each of its words."""
    refs, hyps = list(ref.values()), list(hyp.values())
    n = max(len(refs), len(hyps))
    refs += [()] * (n - len(refs))
    hyps += [()] * (n - len(hyps))
    cost = [[edits(r, h) for h in hyps] for r in refs]
    return sum(cost[i][j] for i, j in enumerate(assignment(cost)))


def _activity(segments: Sequence[Segment], frames: int, frame_s: float) -> np.ndarray:
    """One row per speaker label, 1 in each frame the label speaks in."""
    labels = {s: i for i, s in enumerate(sorted({seg.speaker for seg in segments}))}
    active = np.zeros((len(labels), frames))
    for seg in segments:
        lo, hi = round(seg.start / frame_s), round(seg.end / frame_s)
        active[labels[seg.speaker], max(lo, 0) : min(hi, frames)] = 1.0
    return active


def speaker_error(
    ref: Sequence[Segment], hyp: Sequence[Segment], total_s: float, *, frame_s: float = 0.01
) -> tuple[float, float]:
    """(error, scored) seconds of diarization over `total_s`, cut into `frame_s` frames
    with no collar. A frame's error is the larger of its reference and hypothesis
    speaker counts less the speakers the mapping matches in it: missed, false-alarm
    and confused speech together. The mapping pairs labels one to one to match the
    most frames; scored is the reference's speaker frames."""
    frames = math.ceil(total_s / frame_s)
    r, h = _activity(ref, frames, frame_s), _activity(hyp, frames, frame_s)
    overlap = r @ h.T  # the frames each pair of labels speaks in together
    n = max(overlap.shape)
    cost = np.zeros((n, n))
    cost[: overlap.shape[0], : overlap.shape[1]] = -overlap
    hits = -sum(float(cost[i, j]) for i, j in enumerate(assignment(cost.tolist())))
    error = float(np.maximum(r.sum(axis=0), h.sum(axis=0)).sum()) - hits
    return error * frame_s, float(r.sum()) * frame_s


def word_time_errors(
    ref: Sequence[Word], hyp: Sequence[Word], *, window_s: float = 2.0
) -> tuple[list[float], int]:
    """(start errors, timed): how far each matched word's start is from the
    reference's, and how many of the reference's words are timed, so the share matched
    is the one over the other. Words match by normalized text, each at most once and in
    order on both sides, with starts at most `window_s` apart: the longest such
    sequence of pairs, found as a longest increasing run over the candidate pairs in
    n log n of their count."""
    timed = [(key, w.start) for w in ref if w.start is not None and (key := normalize(w.text))]
    if not timed:
        return [], 0
    by_text: dict[str, list[tuple[float, int]]] = {}  # (start, index) of each hypothesis word
    for j, w in enumerate(hyp):
        if w.start is not None and (key := normalize(w.text)):
            by_text.setdefault(key, []).append((w.start, j))
    for found in by_text.values():
        found.sort()
    errors: list[float] = []  # each pair's start error
    before: list[int] = []  # each pair's predecessor in its run, -1 for none
    tails: list[int] = []  # tails[m]: the least last hypothesis index of a run of m + 1
    tail_pair: list[int] = []  # the pair at that tail
    for key, start in timed:
        found = by_text.get(key, [])
        lo = bisect_left(found, start - window_s, key=_start)
        hi = bisect_right(found, start + window_s, key=_start)
        # Descending, so one reference word extends a run by at most one pair.
        for at, j in sorted(found[lo:hi], key=_index, reverse=True):
            m = bisect_left(tails, j)
            before.append(tail_pair[m - 1] if m else -1)
            errors.append(abs(at - start))
            if m == len(tails):
                tails.append(j)
                tail_pair.append(len(errors) - 1)
            else:
                tails[m], tail_pair[m] = j, len(errors) - 1
    run: list[float] = []
    p = tail_pair[-1] if tail_pair else -1
    while p >= 0:
        run.append(errors[p])
        p = before[p]
    return run[::-1], len(timed)
