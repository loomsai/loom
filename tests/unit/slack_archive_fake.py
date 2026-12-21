"""A workspace export built from a `FakeSlack`'s state, and upload parts held in process
memory, for unit tests of the archive reader and the archive import.

`build_export(fake)` writes the ZIP a workspace export is: `channels.json`, `users.json`
with each member's email and workspace, per channel one `<name>/YYYY-MM-DD.json` per UTC
day with each reply in the file of its own day, and with `dms` the private, direct and
multi-person conversation lists and one day file in each of their folders
(`CONVERSATION_FOLDERS`). Every member and folder carries the same fixed time, so one
state builds the same bytes.

`split(data, n)` cuts the file into upload parts, and `FakeUploads` holds them as
`knowledge.upload` would have stored them: `install(monkeypatch)` answers the upload
lookups (`ingestions.get_upload`, `pg_uploads.get`, and the batch reads
`ingestions.get_uploads` and `pg_uploads.get_many`) and the originals' `blobs.locate`,
`blobs.locate_many` and `blobs.read` from memory, recording each batch read's ids, each
lookup's hashes and each read's hash and thread.
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
import uuid
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain.slack import parse_ts, ts_key, ts_of, utc_day
from server.knowledge.store import blobs, ingestions, pg_uploads
from tests.unit.slack_fake import TEAM, FakeSlack

_STAMP = (2026, 1, 1, 0, 0, 0)  # every member's time in the ZIP
_CREATED = 1767225600  # a channel's creation time in its list entry
CONVERSATION_DAY = date(2026, 1, 2)
# Each conversation list, its one conversation and the folder of its day file.
CONVERSATIONS: tuple[tuple[str, dict[str, Any], str], ...] = (
    (
        "groups.json",
        {"id": "G0PRIVATE1", "name": "private-plans", "is_private": True},
        "private-plans",
    ),
    ("dms.json", {"id": "D0000001", "members": ["U0000ANA1", "U0000BEN1"]}, "D0000001"),
    ("mpims.json", {"id": "G0MPDM0001", "name": "mpdm-a--b-1"}, "mpdm-a--b-1"),
)
CONVERSATION_FOLDERS = tuple(folder for _, _, folder in CONVERSATIONS)


def build_export(
    fake: FakeSlack,
    *,
    team: str = TEAM,
    channels: Sequence[str] | None = None,
    dms: bool = True,
    wrap: str = "",
    method: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    """The export ZIP of `channels` (ids; every channel of `fake` by default). `wrap` puts
    every member under one folder, as an export unpacked and zipped again is."""
    chosen = [fake.channels[c] for c in (fake.channels if channels is None else channels)]
    members: dict[str, Any] = {"channels.json": [_channel(c) for c in chosen]}
    authors: set[str] = set()
    for c in chosen:
        for day, messages in _days(fake, c["id"], team).items():
            members[f"{c['name']}/{day.isoformat()}.json"] = messages
            authors.update(m["user"] for m in messages if m.get("user"))
    members["users.json"] = _users(fake, team, authors)
    if dms:
        at = ts_of(datetime(2026, 1, 2, 9, tzinfo=UTC))
        for listed, entry, folder in CONVERSATIONS:
            members[listed] = [entry]
            said = {"type": "message", "user": "U0000ANA1", "text": "not for import", "ts": at}
            members[f"{folder}/{CONVERSATION_DAY.isoformat()}.json"] = [said]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if wrap:
            zf.mkdir(_folder(wrap))
        for folder in sorted({name.split("/")[0] for name in members if "/" in name}):
            zf.mkdir(_folder(f"{wrap}{folder}/"))
        for name, body in members.items():
            zf.writestr(zipfile.ZipInfo(wrap + name, _STAMP), json.dumps(body), method)
    return buf.getvalue()


def _folder(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, _STAMP)
    info.CRC = info.compress_size = info.file_size = 0
    info.external_attr = (0o40775 << 16) | 0x10  # a directory, as zipfile.mkdir writes one
    return info


def split(data: bytes, part_bytes: int) -> list[bytes]:
    return [data[at : at + part_bytes] for at in range(0, len(data), part_bytes)]


def _channel(c: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": c["id"],
        "name": c["name"],
        "created": _CREATED,
        "is_archived": c["is_archived"],
        "is_general": False,
        "topic": {"value": ""},
        "purpose": {"value": ""},
    }


def _days(fake: FakeSlack, cid: str, team: str) -> dict[date, list[dict[str, Any]]]:
    """The channel's messages by UTC day: top-level messages and roots from `messages`,
    replies from `threads`, each with the fields an export adds."""
    by_ts = {m["ts"]: dict(m) for m in fake.messages.get(cid, [])}
    for (channel, root_ts), thread in fake.threads.items():
        if channel != cid:
            continue
        for m in thread:
            by_ts.setdefault(m["ts"], dict(m))
        # A thread may lack its root, as an export of a channel whose root was deleted does.
        root = by_ts.get(root_ts, {})
        replies = [m for m in thread if m["ts"] != root_ts]
        if root:
            root["replies"] = [{"user": m.get("user", ""), "ts": m["ts"]} for m in replies]
        for m in replies:
            by_ts[m["ts"]]["parent_user_id"] = root.get("user", "")
    days: dict[date, list[dict[str, Any]]] = {}
    for m in sorted(by_ts.values(), key=lambda m: ts_key(m["ts"])):
        m.setdefault("team", team)
        m.setdefault("blocks", [{"type": "rich_text", "elements": []}])
        at = parse_ts(m["ts"])
        assert at is not None, m["ts"]
        days.setdefault(utc_day(at), []).append(m)
    return days


def _users(fake: FakeSlack, team: str, authors: set[str]) -> list[dict[str, Any]]:
    """Every member `fake` knows and every author, each with an email and the workspace."""
    out = []
    for uid in sorted(set(fake.users) | authors):
        user = fake.users.get(uid, {})
        profile = {**(user.get("profile") or {}), "team": team}
        profile.setdefault("email", f"{uid.lower()}@example.com")
        out.append(
            {
                "name": uid.lower(),
                "is_bot": False,
                "deleted": False,
                **user,
                "id": uid,
                "team_id": team,
                "profile": profile,
            }
        )
    return out


@dataclass
class FakeUploads:
    # (org, namespace, sha256) -> the original's bytes
    originals: dict[tuple[str, str, str], bytes] = field(default_factory=dict)
    # (org, namespace, upload id) -> the upload's row as the lookups answer it
    uploads: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)  # hashes `blobs.read` answers None for
    batches: list[list[str]] = field(default_factory=list)  # the ids of each batch read
    locates: list[list[str]] = field(default_factory=list)  # the hashes of each `locate_many`
    reads: list[str] = field(default_factory=list)  # the hash of each `blobs.read`
    read_threads: list[int] = field(default_factory=list)  # the thread of each `blobs.read`

    def put(
        self,
        org: str,
        namespace: str,
        data: bytes,
        *,
        actor: str = "human:admin",
        expires_in: timedelta = timedelta(hours=1),
    ) -> tuple[str, str]:
        """Stores `data` as one upload; its id and sha256."""
        sha = hashlib.sha256(data).hexdigest()
        upload_id = str(uuid.uuid4())
        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        self.originals[(org, namespace, sha)] = data
        self.uploads[(org, namespace, upload_id)] = {
            "upload_id": upload_id,
            "sha256": sha,
            "size": len(data),
            "filename": "export.zip",
            "content_type": "application/zip",
            "format": "",
            "agent": "-",
            "user_id": "-",
            "actor": actor,
            "created_at": now,
            "expires_at": now + expires_in,
        }
        return upload_id, sha

    def put_parts(self, org: str, namespace: str, parts: Sequence[bytes]) -> list[str]:
        """Stores each part as an upload; their hashes, in order."""
        return [self.put(org, namespace, part)[1] for part in parts]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeUploads:
        monkeypatch.setattr(ingestions, "get_upload", self._get_upload)
        monkeypatch.setattr(pg_uploads, "get", self._get)
        monkeypatch.setattr(ingestions, "get_uploads", self._get_uploads)
        monkeypatch.setattr(pg_uploads, "get_many", self._get_many)
        monkeypatch.setattr(blobs, "locate", self._locate)
        monkeypatch.setattr(blobs, "locate_many", self._locate_many)
        monkeypatch.setattr(blobs, "read", self._read)
        return self

    async def _get_upload(
        self, org: str, namespace: str, upload_id: str, *, ch: Any = None
    ) -> dict[str, Any] | None:
        found = self.uploads.get((org, namespace, upload_id))
        return dict(found) if found else None

    async def _get(self, org: str, namespace: str, upload_id: str) -> dict[str, Any] | None:
        return await self._get_upload(org, namespace, upload_id)

    async def _get_uploads(
        self, org: str, namespace: str, upload_ids: Sequence[str], *, ch: Any = None
    ) -> dict[str, dict[str, Any]]:
        self.batches.append(list(upload_ids))
        found = {u: self.uploads.get((org, namespace, u)) for u in upload_ids}
        return {u: dict(row) for u, row in found.items() if row is not None}

    async def _get_many(
        self, org: str, namespace: str, upload_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        return await self._get_uploads(org, namespace, upload_ids)

    async def _locate(
        self, org: str, namespace: str, sha: str, *, ch: Any = None
    ) -> blobs.Stored | None:
        data = self.originals.get((org, namespace, sha))
        return blobs.Stored(len(data), "") if data is not None else None

    async def _locate_many(
        self, org: str, namespace: str, shas: Sequence[str], *, ch: Any = None
    ) -> dict[str, blobs.Stored]:
        self.locates.append(list(shas))
        found = {sha: await self._locate(org, namespace, sha) for sha in shas}
        return {sha: stored for sha, stored in found.items() if stored is not None}

    async def _read(
        self, org: str, namespace: str, sha: str, *, stored: blobs.Stored, ch: Any = None
    ) -> bytes | None:
        self.reads.append(sha)
        self.read_threads.append(threading.get_ident())
        data = self.originals.get((org, namespace, sha))
        if data is None or sha in self.unreadable or len(data) != stored.size:
            return None
        return data


__all__ = [
    "CONVERSATIONS",
    "CONVERSATION_DAY",
    "CONVERSATION_FOLDERS",
    "FakeUploads",
    "build_export",
    "split",
]
