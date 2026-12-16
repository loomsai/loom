"""Five cases of the curator's question walk and draft step in a namespace with a
mirrored document source, as plain data a harness reads.

A case holds one question with its misses (who asked, through which op, and whether
the stored row carries the rule mark), the documents the namespace holds for every
reader, the copies its mirror holds, the answer a scripted model gives, and what the
pass must decide: the question's code, and the address of the document a draft cites.

`knowledge.search` reads the mirror, so a miss through it stores no row. An unmarked
miss is a row stored without the `recorded_rule` column, as a build that does not
state the rule stores it. `expected_code` is None where no row is stored, so the
namespace has no question, and `expected_cited_key` is None where no draft is written.
"""

from __future__ import annotations

import json
from typing import Any

QUESTION = "what is the refund window for annual plans"
# A document the namespace holds for every reader, and one sentence of it.
SHARED_URI = "kb://refunds.md"
ANSWERS = (
    "What is the refund window for annual plans? The refund window for annual plans is "
    "thirty days from the day of purchase."
)
QUOTE = "The refund window for annual plans is thirty days from the day of purchase."
# A document that says nothing on the question.
UNRELATED_URI = "kb://kitchen.md"
UNRELATED = "The office kitchen is cleaned on Fridays and the dishwasher runs overnight."
# What the scripted model answers when it is shown the passage that holds QUOTE.
VALUE = "An annual plan is refunded within thirty days of the day it was bought."
DRAFT = json.dumps({"answer": "fact", "value": VALUE, "quotes": [{"passage": 1, "text": QUOTE}]})

RECORDED = "memory.search"
READS_THE_MIRROR = "knowledge.search"


def _miss(asker: str, *, route: str = RECORDED, marked: bool = True) -> dict[str, Any]:
    return {"asker": asker, "route": route, "marked": marked}


_ANSWERED = [{"uri": SHARED_URI, "content": ANSWERS}]

CASES: tuple[dict[str, Any], ...] = (
    {
        "name": "three_marked_askers",
        "question": QUESTION,
        "misses": [_miss("u1"), _miss("u2"), _miss("u3")],
        "shared_documents": _ANSWERED,
        "mirrored_copies": [UNRELATED],
        "model_answer": DRAFT,
        "expected_code": "drafted",
        "expected_cited_key": SHARED_URI,
    },
    {
        "name": "three_askers_through_a_search_that_reads_the_mirror",
        "question": QUESTION,
        "misses": [
            _miss(asker, route=READS_THE_MIRROR, marked=False) for asker in ("u1", "u2", "u3")
        ],
        "shared_documents": _ANSWERED,
        "mirrored_copies": [UNRELATED],
        "model_answer": DRAFT,
        "expected_code": None,
        "expected_cited_key": None,
    },
    {
        "name": "two_marked_askers_and_one_unmarked",
        "question": QUESTION,
        "misses": [_miss("u1"), _miss("u2"), _miss("u3", marked=False)],
        "shared_documents": _ANSWERED,
        "mirrored_copies": [UNRELATED],
        "model_answer": DRAFT,
        "expected_code": "older_misses",
        "expected_cited_key": None,
    },
    {
        "name": "the_passage_only_in_a_mirrored_copy",
        "question": QUESTION,
        "misses": [_miss("u1"), _miss("u2"), _miss("u3")],
        "shared_documents": [{"uri": UNRELATED_URI, "content": UNRELATED}],
        "mirrored_copies": [ANSWERS],
        "model_answer": DRAFT,
        "expected_code": "no_evidence",
        "expected_cited_key": None,
    },
    {
        "name": "three_marked_askers_and_one_unmarked",
        "question": QUESTION,
        "misses": [_miss("u1"), _miss("u2"), _miss("u3"), _miss("u4", marked=False)],
        "shared_documents": _ANSWERED,
        "mirrored_copies": [UNRELATED],
        "model_answer": DRAFT,
        "expected_code": "drafted",
        "expected_cited_key": SHARED_URI,
    },
)
