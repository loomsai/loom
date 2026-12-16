"""A fake Loom server for `loom ingest-transcript` tests, answering through a patched
`urllib.request.urlopen`: capabilities, namespace.get, grants.list, run.list, the import
and append ops with the server's dedup, the thread reads, the extraction queue, and
conversation.undo_import's scripted answers."""

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any


class Resp:
    def __init__(self, body: dict[str, Any], status: int = 200) -> None:
        self._raw = json.dumps(body).encode("utf-8")
        self.status = status

    def __enter__(self) -> Resp:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def read(self) -> bytes:
        return self._raw


def http_error(url: str, status: int, headers: dict[str, str] | None = None) -> Exception:
    return urllib.error.HTTPError(
        url,
        status,
        "Error",
        headers or {},  # type: ignore[arg-type]
        io.BytesIO(json.dumps({"detail": {"code": f"E{status}", "message": "no"}}).encode()),
    )


class Server:
    """Knobs: `logging_on` (false: the namespace stopped recording after the policy
    read, so a turn write answers `logging_disabled` and a memory.set_from_messages
    that declares `imported` answers 422 `logging_disabled`), `advertise_import_op`,
    `has_import_op`, `ops` (the op names `ops.capabilities` lists), `recording` (the
    policy's switch), `retention_days`, `own`, `owner_email`,
    `fail_policy`, `grants` (rows) or None to refuse grants.list, `runs` (namespace ->
    session id -> runs), `run_list_answers` (scripted `(status, headers)` before the
    real answer), `run_list_refused` (namespaces answering 403), `ignored_args` and
    `degraded` (what every turn write's answer carries under those keys),
    `deleted` (msg ids answered deleted), `removed` (msg ids whose turn was removed and
    left its tombstone, as `remove_batch` leaves them: answered deleted, and left out of
    a memory.set_from_messages that declares a class, which answers without a queue id
    when none is left), `not_indexed` (role -> the `not_indexed` a
    stored turn of that role answers, new or duplicate), `conflict` (answer 409),
    `conflict_after` (the writes answered before every later one answers 409),
    `undo_answers` (scripted `(status, headers, body)`), `extraction_on` (false answers
    memory.set_from_messages' 422 for a declared class), `takes_source_class` (false: an
    older server, which lists no such field and ignores it), `mixed_fleet` (with
    `takes_source_class` false: ops.capabilities lists the field, as a newer replica
    answers it, and memory.set_from_messages ignores it), `queue_failures` (that many
    extraction calls answer 503), `unreadable` (thread ids whose conversation.get answers
    500). `rows` holds the stored turns by (thread, msg id), each with its agent;
    conversation.get and conversation.list read them. `answered` holds each answer given
    (not a refusal), with its op."""

    def __init__(
        self,
        *,
        logging_on: bool = True,
        advertise_import_op: bool = True,
        has_import_op: bool = True,
        recording: bool = True,
        retention_days: int = 0,
        effective_retention_conversations_days: int | None | object = ...,
        fail_policy: bool = False,
        own: bool = True,
        owner_email: str = "",
    ) -> None:
        self.logging_on = logging_on
        self.advertise_import_op = advertise_import_op
        self.has_import_op = has_import_op
        self.ops = ["conversation.append", "conversation.undo_import"]
        self.recording = recording
        self.retention_days = retention_days
        self.effective = (
            retention_days
            if effective_retention_conversations_days is ...
            else effective_retention_conversations_days
        )
        self.fail_policy = fail_policy
        self.own = own
        self.owner_email = owner_email
        self.grants: list[dict[str, Any]] | None = []
        self.grants_truncated = False
        self.runs: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.run_list_answers: list[tuple[int, dict[str, str]]] = []
        self.run_list_refused: set[str] = set()
        self.ignored_args: list[str] = []
        self.degraded: list[str] = []
        self.deleted: set[str] = set()
        self.removed: set[str] = set()
        self.not_indexed: dict[str, str] = {}
        self.conflict = False
        self.conflict_after: int | None = None
        self.undo_answers: list[tuple[int, dict[str, str], dict[str, Any]]] = []
        self.extraction_on = True
        self.takes_source_class = True
        self.mixed_fleet = False
        self.queue_failures = 0
        self.unreadable: set[str] = set()
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.answered: list[tuple[str, dict[str, Any]]] = []
        self.headers: list[dict[str, str]] = []

    def posted(self, op: str) -> list[dict[str, Any]]:
        return [body for name, body in self.requests if name == op]

    def urlopen(self, req: Any, timeout: float = 0) -> Resp:
        url = getattr(req, "full_url", "")
        op = url.rsplit("/v1/", 1)[-1]
        body = json.loads(req.data or b"{}")
        self.requests.append((op, body))
        self.headers.append(dict(req.header_items()))
        handler = getattr(self, "_" + op.replace(".", "_"), None)
        if handler is None:
            raise AssertionError(f"unexpected URL {url}")
        answer: Resp = handler(url, body)
        self.answered.append((op, json.loads(answer.read())))
        return answer

    def _ops_capabilities(self, url: str, body: dict[str, Any]) -> Resp:
        names = list(self.ops) + (["conversation.import"] if self.advertise_import_op else [])
        listed = self.takes_source_class or self.mixed_fleet
        extract = ["messages", *(["source_class"] if listed else [])]
        ops = [{"name": n} for n in names]
        return Resp(
            {"ops": [*ops, {"name": "memory.set_from_messages", "request_fields": extract}]}
        )

    def _namespace_get(self, url: str, body: dict[str, Any]) -> Resp:
        if self.fail_policy:
            raise urllib.error.URLError("timeout")
        from server.identity.api.models import NamespaceGetOutput

        out = NamespaceGetOutput(
            found=True,
            namespace=body["namespace"],
            conversation_logging_enabled=self.recording,
            retention_days=self.retention_days,
            effective_retention_conversations_days=self.effective,  # type: ignore[arg-type]
            own=self.own,
            owner_email=self.owner_email or None,
        )
        return Resp(out.model_dump(mode="json"))

    def _grants_list(self, url: str, body: dict[str, Any]) -> Resp:
        if self.grants is None:
            raise http_error(url, 403)
        return Resp({"rows": self.grants, "truncated": self.grants_truncated})

    def _run_list(self, url: str, body: dict[str, Any]) -> Resp:
        if self.run_list_answers:
            status, headers = self.run_list_answers.pop(0)
            raise http_error(url, status, headers)
        if body["namespace"] in self.run_list_refused:
            raise http_error(url, 403)
        runs = self.runs.get(body["namespace"], {}).get(body["session_id"], [])
        return Resp({"runs": runs})

    def _conversation_import(self, url: str, body: dict[str, Any]) -> Resp:
        if not self.has_import_op:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        return self._store(url, body)

    def _conversation_append(self, url: str, body: dict[str, Any]) -> Resp:
        return self._store(url, body)

    def _store(self, url: str, body: dict[str, Any]) -> Resp:
        self.calls.append(body)
        if self.conflict or (
            self.conflict_after is not None and len(self.calls) > self.conflict_after
        ):
            raise urllib.error.HTTPError(
                url,
                409,
                "Conflict",
                {},  # type: ignore[arg-type]
                io.BytesIO(b'{"detail": {"code": "EMBEDDING_KEY_CONFLICT", "message": "x"}}'),
            )
        answer: dict[str, Any] = {"msg_id": body["msg_id"], "ignored_args": self.ignored_args}
        if self.degraded:
            answer["degraded"] = self.degraded
        if not self.logging_on:
            return Resp({**answer, "stored": False, "reason": "logging_disabled"})
        if body["msg_id"] in self.deleted | self.removed:
            return Resp({**answer, "stored": False, "reason": "deleted"})
        not_indexed = self.not_indexed.get(body["role"], "")
        answer |= {"stored": True, "indexed": not not_indexed, "not_indexed": not_indexed}
        key = (body["thread_id"], body["msg_id"])
        if key in self.rows:
            return Resp({**answer, "reason": "duplicate"})
        self.rows[key] = body
        return Resp({**answer, "reason": ""})

    def remove_batch(self, batch: str) -> int:
        """What conversation.undo_import leaves: the batch's turns tombstoned. Returns
        how many it removed."""
        batches = {k: row.get("metadata", {}).get("import_batch") for k, row in self.rows.items()}
        gone = [k for k, b in batches.items() if b == batch]
        for key in gone:
            self.removed.add(self.rows.pop(key)["msg_id"])
        return len(gone)

    def _thread(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        agent = body["agent"]
        return [
            {"msg_id": mid, "agent": row["agent"]}
            for (tid, mid), row in self.rows.items()
            if tid == body["thread_id"] and agent in ("*", "-", row["agent"])
        ]

    def _page(self, rows: list[dict[str, Any]], start: int, limit: int) -> dict[str, Any]:
        end = start + limit
        return {"rows": rows[start:end], "next_cursor": str(end) if end < len(rows) else None}

    def _conversation_get(self, url: str, body: dict[str, Any]) -> Resp:
        if body["thread_id"] in self.unreadable:
            raise http_error(url, 500)
        rows = self._thread(body)
        answer: dict[str, Any] = {"found": bool(rows), "msg_count": len(rows)}
        if body.get("include_messages"):
            page = self._page(rows, 0, body["limit"])
            answer |= {"messages": page["rows"], "next_cursor": page["next_cursor"]}
        return Resp(answer)

    def _conversation_list(self, url: str, body: dict[str, Any]) -> Resp:
        return Resp(self._page(self._thread(body), int(body["cursor"]), body["limit"]))

    def _memory_set_from_messages(self, url: str, body: dict[str, Any]) -> Resp:
        if self.queue_failures:
            self.queue_failures -= 1
            raise http_error(url, 503)
        if not self.extraction_on and self.takes_source_class and "source_class" in body:
            detail = {"code": "VALIDATION_FAILED", "reason": "declared_source_class_off"}
            raise urllib.error.HTTPError(
                url, 422, "Unprocessable", {}, io.BytesIO(json.dumps({"detail": detail}).encode())
            )  # type: ignore[arg-type]
        if (
            not self.logging_on
            and self.takes_source_class
            and body.get("source_class") == "imported"
        ):
            detail = {"code": "VALIDATION_FAILED", "reason": "logging_disabled"}
            raise urllib.error.HTTPError(
                url, 422, "Unprocessable", {}, io.BytesIO(json.dumps({"detail": detail}).encode())
            )  # type: ignore[arg-type]
        ignored = [] if self.takes_source_class else ["source_class"]
        live = [m for m in body["messages"] if m.get("msg_id") not in self.removed]
        if "source_class" in body and self.takes_source_class and not live:
            return Resp({"deferred": False, "queue_id": "", "written": [], "ignored_args": []})
        return Resp({"deferred": True, "queue_id": "q", "ignored_args": ignored})

    def _conversation_undo_import(self, url: str, body: dict[str, Any]) -> Resp:
        status, headers, answer = self.undo_answers.pop(0)
        if status != 200:
            raise http_error(url, status, headers)
        return Resp({"batch_id": body["batch_id"], **answer})
