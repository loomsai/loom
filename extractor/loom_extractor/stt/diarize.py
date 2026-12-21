"""Speaker clustering over a whole recording: `segments` runs the segmentation and
embedding models and clusters every speech turn in one pass, so a speaker keeps one
label from the first minute to the last; `relabel` is pure."""

from __future__ import annotations

import math
import os
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from loom_extractor.stt.model import SpeakerSegment

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

CLUSTER_THRESHOLD = 0.9  # the clustering's distance threshold: turns closer share a speaker
MIN_SPEAKER_S = 8.0


def segments(audio: npt.NDArray[np.float32], models_dir: str, threads: int) -> list[SpeakerSegment]:
    """Each speech turn of `audio` with its speaker cluster, in time order."""
    import sherpa_onnx as so

    root = os.path.join(models_dir, "diarize")
    config = so.OfflineSpeakerDiarizationConfig(
        segmentation=so.OfflineSpeakerSegmentationModelConfig(
            pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=os.path.join(root, "segmentation.onnx")
            ),
            num_threads=threads,
        ),
        embedding=so.SpeakerEmbeddingExtractorConfig(
            model=os.path.join(root, "embedding.onnx"), num_threads=threads
        ),
        clustering=so.FastClusteringConfig(num_clusters=-1, threshold=CLUSTER_THRESHOLD),
    )
    found = so.OfflineSpeakerDiarization(config).process(audio).sort_by_start_time()
    return [SpeakerSegment(float(s.start), float(s.end), int(s.speaker)) for s in found]


def _nearest_kept(
    by_cluster: Mapping[int, Sequence[SpeakerSegment]], kept: Sequence[int]
) -> dict[int, int]:
    """Each cluster's kept cluster: itself when kept, else the kept one with a segment
    nearest in time to one of its own. The kept segments are put in time order once,
    and each other segment finds its nearest by bisection, not by reading them all."""
    rank = {c: i for i, c in enumerate(kept)}
    segs = sorted((s for c in kept for s in by_cluster[c]), key=lambda s: s.start)
    starts = [s.start for s in segs]
    last: list[SpeakerSegment] = []  # last[i]: of segs[: i + 1], the one that ends last
    for s in segs:
        last.append(s if not last or s.end > last[-1].end else last[-1])
    into = {c: c for c in kept}
    for c, own in by_cluster.items():
        if c in rank:
            continue
        best = (math.inf, 0)  # (gap, rank)
        for x in own:
            # Of the kept segments starting before `x` ends, the one that ends last is
            # nearest it; of those starting at or after, the first.
            i = bisect_left(starts, x.end)
            if i:
                y = last[i - 1]
                best = min(best, (max(x.start - y.end, 0.0), rank[y.cluster]))
            if i < len(segs):
                y = segs[i]
                best = min(best, (y.start - x.end, rank[y.cluster]))
        into[c] = kept[best[1]]
    return into


def relabel(
    found: Sequence[SpeakerSegment], *, min_speaker_s: float = MIN_SPEAKER_S
) -> list[SpeakerSegment]:
    """`found` with each cluster of under `min_speaker_s` in total merged into the
    larger cluster nearest it in time (all into the largest when none is that long),
    and clusters numbered from 0 by first appearance."""
    by_cluster: dict[int, list[SpeakerSegment]] = defaultdict(list)
    for s in found:
        by_cluster[s.cluster].append(s)
    total = {c: sum(s.end - s.start for s in segs) for c, segs in by_cluster.items()}
    kept = [c for c in by_cluster if total[c] >= min_speaker_s]
    if not kept and total:
        kept = [max(total, key=lambda c: total[c])]
    into = _nearest_kept(by_cluster, kept)
    order: dict[int, int] = {}
    out = []
    for s in sorted(found, key=lambda s: (s.start, s.end)):
        label = order.setdefault(into[s.cluster], len(order))
        out.append(SpeakerSegment(s.start, s.end, label))
    return out
