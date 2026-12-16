"""The read every route that stores document text makes before it stores anything: what
the required regression suites of the namespace say about the text.

A route calls `require` (one document) or `admit` (several) where it checks that its
row is storable: before the original's bytes are stored, before the embedding call and
before any chunk row. The admission it gets back goes to
`documents.insert_one` / `insert_many`, which refuse a live row it does not name.

The read is sequentially consistent and never cached: a per-process copy of "this
namespace has no required suite" would let a replica that did not serve the publish
write unchecked. A namespace with no required suite pays one statement, the selections
read; a covered address pays the counts of its result sets and, unless they are
satisfied, the read of its live head. A read that fails refuses the write (503)."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from server.core.ch import sequential_reads
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError, ChecksRequiredError
from server.identity.app.request_scope import request_narrowed
from server.knowledge.app import suite_checks
from server.knowledge.domain import document_gate
from server.knowledge.domain.document_gate import SATISFIED, DocumentAdmission, Pair
from server.knowledge.store import documents as documents_repo
from server.memory.domain.suite_gate import SUITES_UNREAD

log = logging.getLogger("loom.knowledge.document_gate")


async def admit(org: str, namespace: str, entries: Iterable[Pair]) -> DocumentAdmission:
    """What the required suites of `(org, namespace)` say about each `(source_uri,
    content_sha256)` of `entries`: the pairs that may be written and the held ones.
    BackendUnavailableError when the suites or a head could not be read."""
    pairs = list(dict.fromkeys(entries))
    if not pairs:
        return DocumentAdmission(org, namespace)
    try:
        with sequential_reads():
            checks = await suite_checks.for_documents(org, namespace, pairs, required_only=True)
            # Only an address whose text is not satisfied needs its head: the head that
            # already holds the hash is the one other way through.
            unsatisfied = sorted(
                {uri for (uri, _), check in checks.items() if check.state != SATISFIED}
            )
            heads = await documents_repo.document_heads(org, namespace, unsatisfied)
    except Exception as e:  # any failure: an unread suite or head refuses new text
        log.warning("document suite read failed for %s/%s: %s", org, namespace, error_summary(e))
        raise BackendUnavailableError(SUITES_UNREAD) from e
    return document_gate.decide(
        org, namespace, pairs, checks, {uri: head.content_sha256 for uri, head in heads.items()}
    )


def held_wire(admission: DocumentAdmission) -> list[dict[str, Any]]:
    """The held documents of `admission` as the request may read them: a token
    narrowed below the namespace reads no state and no counts."""
    narrowed = request_narrowed()
    return [entry.wire(narrowed=narrowed) for entry in admission.held]


def refusal(admission: DocumentAdmission) -> ChecksRequiredError:
    """The 409 that names every document `admission` holds, as `held_wire` serves
    them."""
    return ChecksRequiredError(admission.held, narrowed=request_narrowed())


async def require(
    org: str, namespace: str, source_uri: str, content_sha256: str
) -> DocumentAdmission:
    """`admit` for one document; ChecksRequiredError when a required suite holds it."""
    admission = await admit(org, namespace, [(source_uri, content_sha256)])
    if admission.held:
        raise refusal(admission)
    return admission
