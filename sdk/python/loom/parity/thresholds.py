"""The parity replay's query classes and its coverage and retrieval thresholds: the one
copy every gate on a replay reads. `loom.parity.report` judges a replay on them, and
`bench/_gate.parity_thresholds` returns them to a bench that gates on them itself."""

from __future__ import annotations

from typing import Final

IDENTIFIER_CLASSES: Final = ("identifier_only", "identifier_with_meaning")
LITERAL_CLASSES: Final = (*IDENTIFIER_CLASSES, "all_words")
CLASSES: Final = ("semantic", *LITERAL_CLASSES, "filter_heavy", "chat_history")
# Each identifier-class cell finds every expected document the baseline found.
IDENTIFIER_RECALL_MIN: Final = 1.0
# Each literal-class cell agrees with the baseline at its own depth, at the run's k.
LITERAL_OVERLAP_MIN: Final = 0.95
# Baseline documents with no Loom address.
UNMAPPED_MAX: Final = 0
# Documents still upstream that no checked token reads, with no reason recorded.
NOT_FOUND_MAX: Final = 0
# Documents the reference token reads and the query's principal does not, waivers left
# out; judged only when a reference token is mapped.
REACH_LOSS_MAX: Final = 0
# Queries whose recorded filter the replay cannot send or the server did not apply.
NOT_COMPARABLE_MAX: Final = 0
# Documents that hold a query's identifier only inside a longer one; judged only with
# --identifier-gate.
DECOYS_MAX: Final = 0
# Rank-biased overlap's persistence: the weight of each next rank.
RBO_P: Final = 0.9
