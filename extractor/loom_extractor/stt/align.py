"""Recognition and word times: `recognize` runs the transducer over each speech
region; `words_of` (pure) joins its tokens into words timed in the recording."""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import TYPE_CHECKING

from loom_extractor.stt.decode import SAMPLE_RATE
from loom_extractor.stt.model import RawWord, Region

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

WORD_END_CAP_S = 0.6  # a word ends at most this long after its last token starts
_WORD_START = " "  # the recognizer marks a token that starts a word with a leading space


def words_of(
    tokens: Sequence[str],
    times: Sequence[float],
    logprobs: Sequence[float] | None,
    region: Region,
) -> list[RawWord]:
    """The words of one region's tokens: a word starts at its first token's time and
    ends at the earliest of its last token's time plus WORD_END_CAP_S, the next word's
    start and the region's end; its log-probability is its tokens' mean."""
    groups: list[list[int]] = []
    for i, token in enumerate(tokens):
        if token.startswith(_WORD_START) or not groups:
            groups.append([i])
        else:
            groups[-1].append(i)
    starts = [region.start + times[g[0]] for g in groups]
    words = []
    for n, g in enumerate(groups):
        text = "".join(tokens[i] for i in g).strip()
        if not text:
            continue
        nxt = starts[n + 1] if n + 1 < len(groups) else region.end
        end = min(region.start + times[g[-1]] + WORD_END_CAP_S, nxt, region.end)
        start = min(starts[n], end)
        lp = None if logprobs is None else sum(logprobs[i] for i in g) / len(g)
        words.append(RawWord(text, round(start, 3), round(end, 3), True, lp))
    return words


def recognize(
    audio: npt.NDArray[np.float32], regions: Sequence[Region], models_dir: str, threads: int
) -> list[RawWord]:
    """The words of every region, in order."""
    import onnx_asr
    import onnxruntime as rt

    options = rt.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    # The model type comes from the pinned config.json beside the model files.
    model = onnx_asr.load_model(
        path=os.path.join(models_dir, "asr"), quantization="int8", sess_options=options
    ).with_timestamps()
    words: list[RawWord] = []
    for r in regions:
        piece = audio[int(r.start * SAMPLE_RATE) : int(r.end * SAMPLE_RATE)]
        result = model.recognize(piece, sample_rate=SAMPLE_RATE)
        if result.tokens and result.timestamps:
            words += words_of(result.tokens, result.timestamps, result.logprobs, r)
    return words
