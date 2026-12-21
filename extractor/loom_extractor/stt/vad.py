"""Voice activity: the speech regions of a recording, from a frame-level speech
probability model. `frames_to_regions` is pure; `speech_regions` runs the model."""

from __future__ import annotations

import itertools
import math
import os
from collections.abc import Sequence
from typing import TYPE_CHECKING

from loom_extractor.stt.decode import SAMPLE_RATE
from loom_extractor.stt.model import Region

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

FRAME = 512  # samples per probability at 16 kHz: 32 ms
_CONTEXT = 64  # samples of the frame before that the model reads with each frame
THRESHOLD = 0.5
MIN_SILENCE_S = 1.0
PAD_S = 0.2
MAX_REGION_S = 30.0
MIN_REGION_S = 0.25
_SPLIT_WINDOW_S = 10.0  # a long region splits at its quietest frame in this last span


def _runs(probs: Sequence[float], threshold: float) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start = -1
    for i, p in enumerate(probs):
        if p >= threshold and start < 0:
            start = i
        elif p < threshold and start >= 0:
            runs.append((start, i))
            start = -1
    if start >= 0:
        runs.append((start, len(probs)))
    return runs


def _cuts(lo: int, hi: int, probs: Sequence[float], longest: int, window: int) -> list[int]:
    """Where frames `lo` to `hi` are cut into pieces of at most `longest` frames: each
    at the quietest frame of the piece's last `window` frames."""
    cuts = []
    while hi - lo > longest:
        lo = min(range(lo + longest - window, lo + longest), key=lambda i: (probs[i], -i))
        cuts.append(lo)
    return cuts


def frames_to_regions(
    probs: Sequence[float],
    frame_s: float,
    *,
    threshold: float = THRESHOLD,
    min_silence_s: float = MIN_SILENCE_S,
    pad_s: float = PAD_S,
    max_region_s: float = MAX_REGION_S,
    min_region_s: float = MIN_REGION_S,
) -> list[Region]:
    """Speech regions from one probability per frame: runs at or above `threshold`
    joined across gaps under `min_silence_s`, those under `min_region_s` dropped, the
    rest padded by `pad_s` and clipped to the recording, and each over `max_region_s`
    cut, with no pad at a cut, at its quietest frame within ten seconds of the bound."""
    merged: list[tuple[int, int]] = []
    for start, end in _runs(probs, threshold):
        if merged and (start - merged[-1][1]) * frame_s < min_silence_s:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    longest = int(max_region_s / frame_s) - 1  # a padded end adds under a frame
    window = min(longest, int(_SPLIT_WINDOW_S / frame_s))
    total = len(probs) * frame_s
    regions = []
    for start, end in merged:
        if (end - start) * frame_s < min_region_s:
            continue
        lo, hi = max(0.0, start * frame_s - pad_s), min(total, end * frame_s + pad_s)
        cuts = _cuts(math.ceil(lo / frame_s), int(hi / frame_s), probs, longest, window)
        bounds = [lo, *(c * frame_s for c in cuts), hi]
        regions += [Region(round(a, 3), round(b, 3)) for a, b in itertools.pairwise(bounds)]
    return regions


def probabilities(audio: npt.NDArray[np.float32], model: str) -> list[float]:
    """The model's speech probability for each whole frame of `audio`."""
    import numpy as np
    import onnxruntime as rt

    options = rt.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    session = rt.InferenceSession(model, options, providers=["CPUExecutionProvider"])
    state = np.zeros((2, 1, 128), np.float32)
    context = np.zeros((1, _CONTEXT), np.float32)
    rate = np.array(SAMPLE_RATE, np.int64)
    probs = []
    for at in range(0, len(audio) - FRAME + 1, FRAME):
        x = np.concatenate([context, audio[at : at + FRAME].reshape(1, -1)], axis=1)
        out, state = session.run(None, {"input": x, "state": state, "sr": rate})
        context = x[:, -_CONTEXT:]
        probs.append(float(out[0, 0]))
    return probs


def speech_regions(audio: npt.NDArray[np.float32], models_dir: str) -> list[Region]:
    probs = probabilities(audio, os.path.join(models_dir, "vad", "vad.onnx"))
    return frames_to_regions(probs, FRAME / SAMPLE_RATE)
