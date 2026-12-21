"""The loom.cursors consumers under which the originals sweep (`blob_gc`) keeps its
positions under the Postgres authority. A ClickHouse-only deployment keeps none."""

from __future__ import annotations

# The sha each namespace's walk stopped after, a row of that namespace: a page of catalog
# candidates may hold none to delete, so a pass reads a bounded part of a large namespace
# and the next goes on from there. The namespace erasure deletes the row.
SWEEP_POSITIONS = "document_blob_gc.sweep"
# The namespace the walk across namespaces swept last, a JSON [org, namespace] under org
# '', so a pass cut at its deadline does not start the walk over.
NAMESPACES_CURSOR = "document_blob_gc.namespaces"
# The key the bytes walk freed up to, a JSON [org, namespace, sha256] under org ''.
BYTES_CURSOR = "document_blob_gc.bytes"
