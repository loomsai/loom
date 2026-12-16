"""A pending SCIP batch and a fake code repository that serves it, shared by the
`code_scip_apply` worker's unit tests."""

from __future__ import annotations


def pending_batch(ns: str, batch_id: str) -> dict:
    """One complete pending batch of a single part, as the poll returns it."""
    return {
        "org": "clickhouse",
        "namespace": ns,
        "batch_id": batch_id,
        "commit_sha": b"c" * 40,
        "base_sha": b"\x00" * 40,
        "total_parts": 1,
        "producer": "scip-python",
        "created_at": None,
    }


class FakeApplyRepo:
    """The repository calls the apply worker makes, recorded: the polls, the batch
    status writes and the watermark writes with their times."""

    def __init__(self, batches: list[dict], payloads: dict[str, str] | None = None) -> None:
        self.batches = batches
        self.payloads = payloads or {}  # batch_id -> its one part's payload
        self.polls: list[dict] = []
        self.upserts: list[tuple[str, str, str]] = []
        self.states: list[tuple[str, str, str]] = []
        self.states_at: list[tuple[str, object]] = []
        self.fail_mark: set[str] = set()

    async def pending_scip_batches(self, **kw):
        self.polls.append(kw)
        return self.batches

    async def scip_parts(self, org, ns, batch_id):
        payload = self.payloads.get(batch_id, '{"commit": "' + "c" * 40 + '"}')
        return [{"seq": 0, "payload": payload, "payload_hash": b""}]

    async def upsert_scip_batch(self, org, ns, batch_id, **kw):
        if kw["status"] == "failed" and batch_id in self.fail_mark:
            raise RuntimeError("insert timed out")
        self.upserts.append((ns, batch_id, kw["status"]))

    async def set_state(self, org, ns, key, value, detail="", at=None):
        self.states.append((ns, key, value))
        self.states_at.append((key, at))
