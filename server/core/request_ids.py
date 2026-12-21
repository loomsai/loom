"""A request's id: the caller's `X-Request-Id` when it is one short token, else a fresh
one, bound to the request's log lines and ClickHouse queries. The op transports and the
routes outside the op registry (the assistant's chat route) take it the same way."""

from __future__ import annotations

import re
import uuid

# The request id is the second word of the query tag, so a caller's id is used only
# when it is one short token.
CALLER_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def request_id_from(header: str | None) -> str:
    """The caller's `X-Request-Id` when it is 1-64 letters, digits, `.`, `_` or `-`;
    otherwise a fresh uuid, which the response echoes in its place."""
    if header and CALLER_REQUEST_ID.fullmatch(header):
        return header
    return str(uuid.uuid4())


def bind_request(op_name: str, request_id: str) -> None:
    """Attribute the rest of this request to `request_id`: its log lines
    (`request_id_var`) and its ClickHouse queries (`<op> <request_id>` as
    `log_comment`), so a ledger row, a query_log row and a log line join on
    one id whichever transport served the call."""
    from server.core.ch import set_query_tag
    from server.core.logging_config import request_id_var

    request_id_var.set(request_id)
    set_query_tag(f"{op_name} {request_id}")
