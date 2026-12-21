"""Record, neutralize and judge what each person's own credential lists and fetches in a
test workspace of the `notion` kind.

A person with test accounts on a workspace of synthetic pages runs it; CI never calls
the upstream and replays the committed sets instead. The procedure is in
docs/architecture/source-contract.md, "Person listing":

    python source_worker/qualification/record_person_listing.py record --kind notion \
        --epoch e0 --ground-truth FILE --person NAME=TOKEN_FILE [...] --raw-out DIR
    # remove the revoked person's access to the revoked page in the store, then
    python source_worker/qualification/record_person_listing.py record --kind notion \
        --epoch e1 --person NAME=TOKEN_FILE --raw-out DIR
    python source_worker/qualification/record_person_listing.py neutralize DIR --out SET
    python source_worker/qualification/record_person_listing.py judge SET [--json] [--write]

`record` writes one file a request, `DIR/persons/<name>/<epoch>/<nnnn>.json`, with the
request (method, path, query and a POST's body) and the answer (status and body), never a
header. A raw recording holds upstream ids, so DIR is outside the repository.
`neutralize` rewrites the whole tree with one map held in memory, and `judge` replays each
person's epochs through the same walk and fetches and prints the verdict of
`loom_source_worker.person_listing.judge`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

import httpx
from loom_source_worker.person_listing import (
    GroundTruth,
    PersonObservation,
    TruthRefused,
    Verdict,
    judge,
)
from record_mapped import UUID_RE, write_json

# The API version the request and response shapes follow: the server client's.
API_VERSION = "2026-03-11"
# Seconds between two requests, sent one at a time: the store's documented rate.
PACE_S = 0.35
REQUESTS_MAX = 5_000  # not a setting: the size of a test workspace, a person and epoch
RETRIES = 3  # not a setting: how often a transient answer is asked again
_RETRY_S = 1.0  # not a setting: the wait before a retry when the answer names none
_TIMEOUT_S = 30.0
_API = "https://api.notion.com"
_PAGE_SIZE = 100  # the most the store hands out
_REFUSED = frozenset({403, 404})
# Block types whose children are other pages or databases, never read into a page.
_OTHER_PAGES = frozenset({"child_page", "child_database"})
# An id in the store's dashed form, the only form a request path takes.
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TOKEN = re.compile(r"[\x21-\x7e]{8,256}")
_REPO = Path(__file__).resolve().parents[2]


class Refused(Exception):
    """A run that cannot go on; the message says why, and the command exits 2."""


class FixtureMiss(Refused):
    """A replayed request no recorded exchange answers. It is never answered 404, which the
    walk would read as a refusal."""


Opened = Literal["refused", "opened"]


@dataclass(frozen=True, slots=True)
class Epoch:
    """What one person's credential answered in one epoch."""

    listed: frozenset[str]
    content: Any = None  # the invariant item's content, for an invariant person before revocation
    opened: Opened | None = None  # the revoked item's open, for the revoked person after it


class Upstream:
    """One person's requests in one epoch, one at a time and `pace_s` apart. A transient
    answer (429, 5xx, a timeout, a dropped connection) is asked again `RETRIES` times after
    the store's Retry-After, then the run stops, so a transient never drops an item and is
    never read as a refusal. `keep` receives each final exchange, and a repeated GET is
    answered from the first."""

    def __init__(
        self,
        client: httpx.Client,
        *,
        pace_s: float = 0.0,
        sleep: Callable[[float], None] = time.sleep,
        keep: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._client = client
        self._pace_s = pace_s
        self._sleep = sleep
        self._keep = keep
        self._read: dict[str, tuple[int, Any]] = {}
        self._attempts = 0
        self._sent = 0

    def ask(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        """The status and body of a 2xx, 403 or 404 answer; any other stops the run."""
        request: dict[str, Any] = {"method": method, "path": path, "query": query or {}}
        if body is not None:
            request["body"] = body
        key = _canonical(request)
        if method == "GET" and key in self._read:
            return self._read[key]
        if self._sent >= REQUESTS_MAX:
            raise Refused(
                f"the workspace needs more than {REQUESTS_MAX} requests a person and epoch;"
                " use a smaller test workspace"
            )
        self._sent += 1
        status, answer = self._send(method, path, query, body)
        if status < 300 and not isinstance(answer, dict):
            raise Refused(f"{method} {path} answered no JSON object")
        if self._keep is not None:
            self._keep({"request": request, "response": {"status": status, "body": answer}})
        if method == "GET":
            self._read[key] = status, answer
        return status, answer

    def _send(
        self, method: str, path: str, query: dict[str, str] | None, body: dict[str, Any] | None
    ) -> tuple[int, Any]:
        for attempt in range(RETRIES + 1):
            if self._attempts:
                self._sleep(self._pace_s)
            self._attempts += 1
            wait = _RETRY_S
            try:
                response = self._client.request(method, path, params=query, json=body)
            except httpx.TimeoutException:
                transient = "a timeout"
            except httpx.TransportError:  # a dropped or refused connection
                transient = "a connection error"
            else:
                status = response.status_code
                if 200 <= status < 300 or status in _REFUSED:
                    return status, _body(response)
                if status != 429 and status < 500:
                    raise Refused(f"{method} {path} answered {status}")
                transient, wait = str(status), _retry_after(response)
            if attempt == RETRIES:
                raise Refused(f"{method} {path} answered {transient} {RETRIES + 1} times")
            self._sleep(wait)
        raise AssertionError("unreachable: the last attempt returns or raises")


def _body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _retry_after(response: httpx.Response) -> float:
    try:
        return max(0.0, float(response.headers.get("Retry-After", _RETRY_S)))
    except ValueError:
        return _RETRY_S


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _id(value: object) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _listing(
    up: Upstream, method: str, path: str, payload: dict[str, Any] | None = None
) -> list[dict[str, Any]] | None:
    """Every result of a paged listing, following its cursors; None when the upstream
    refuses its first page (403, 404). A refusal of a later page stops the run, so what the
    pages before it listed is never dropped. A next cursor already followed stops it too:
    a repeated GET is answered from the first, so following it again would never end. A
    GET takes its cursor in the query, a POST in its body."""
    results: list[dict[str, Any]] = []
    cursor: dict[str, str] = {}
    followed: set[str] = set()
    while True:
        if method == "GET":
            status, answer = up.ask(method, path, query={"page_size": str(_PAGE_SIZE)} | cursor)
        else:
            body = (payload or {}) | {"page_size": _PAGE_SIZE} | cursor
            status, answer = up.ask(method, path, body=body)
        if status in _REFUSED:
            if cursor:
                raise Refused(f"{method} {path} answered {status} after its first page")
            return None
        results.extend(r for r in answer.get("results") or [] if isinstance(r, dict))
        following = answer.get("next_cursor")
        if not answer.get("has_more") or not isinstance(following, str) or not following:
            return results
        if following in followed:
            raise Refused(f"{method} {path} answered a cursor it already followed")
        followed.add(following)
        cursor = {"start_cursor": following}


def _search(up: Upstream, kind: str) -> list[dict[str, Any]]:
    body = {"filter": {"property": "object", "value": kind}}
    results = _listing(up, "POST", "/v1/search", body)
    if results is None:
        raise Refused(f"the search for {kind} objects was refused")
    return [result for result in results if result.get("object") == kind]


def children(
    up: Upstream, block_id: str, above: frozenset[str] = frozenset()
) -> list[dict[str, Any]] | None:
    """A block's children in order, nested as the server client's `page_blocks` nests
    them: a block with children carries them under `children`, a synced copy carries its
    original's, and child pages and databases are not read into it. A block whose children
    the upstream refuses (403, 404) is marked `unreadable`; None when it refuses the first
    block's own. `above` holds the blocks this one sits in, never read again inside it."""
    listed = _listing(up, "GET", f"/v1/blocks/{block_id}/children")
    if listed is None:
        return None
    inside = above | {block_id}
    blocks = [dict(block) for block in listed]  # an answer read again is not changed
    for block in blocks:
        synced = _dict(_dict(block.get("synced_block")).get("synced_from"))
        if block.get("type") in _OTHER_PAGES or not (block.get("has_children") or synced):
            continue
        nested = _id(synced.get("block_id") or block.get("id"))
        if nested is None or nested in inside:
            continue
        read = children(up, nested, inside)
        if read is None:
            block["unreadable"] = True
        else:
            block["children"] = read
    return blocks


def _flat(blocks: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for block in blocks:
        yield block
        yield from _flat(block.get("children") or [])


def _open(up: Upstream, item: str) -> Opened:
    status, _ = up.ask("GET", f"/v1/pages/{item}")
    return "refused" if status in _REFUSED else "opened"


class _Walk:
    """The pages, data sources and databases one walk has found, each read once. A page in
    the trash is never listed: the server's sync reads it as absent."""

    def __init__(self, up: Upstream) -> None:
        self.up = up
        self.pages: set[str] = set()
        self.todo: deque[str] = deque()
        self.sources: set[str] = set()
        self.databases: set[str] = set()

    def page(self, value: object) -> None:
        if (page_id := _id(value)) is not None and page_id not in self.pages:
            self.pages.add(page_id)
            self.todo.append(page_id)

    def child_page(self, value: object) -> None:
        """A page named in another page's blocks, listed only once its own read answers, as
        the server's sync lists a child page: a block names a child page whether or not the
        person may open it."""
        if (page_id := _id(value)) is not None and page_id not in self.pages:
            status, page = self.up.ask("GET", f"/v1/pages/{page_id}")
            if status not in _REFUSED and not page.get("in_trash"):
                self.page(page_id)

    def source(self, value: object) -> None:
        if (source_id := _id(value)) is None or source_id in self.sources:
            return
        self.sources.add(source_id)
        for result in _listing(self.up, "POST", f"/v1/data_sources/{source_id}/query") or []:
            if result.get("object") == "page" and not result.get("in_trash"):
                self.page(result.get("id"))

    def database(self, value: object) -> None:
        if (database_id := _id(value)) is None or database_id in self.databases:
            return
        self.databases.add(database_id)
        status, answer = self.up.ask("GET", f"/v1/databases/{database_id}")
        if status not in _REFUSED:
            for source in answer.get("data_sources") or []:
                self.source(_dict(source).get("id"))


def walk(up: Upstream) -> frozenset[str]:
    """The page ids a person's credential lists outside the trash: the pages search names,
    the pages of every data source search names, and, in the blocks of each page found, the
    child pages whose own read answers and the pages of its child databases. A 403 or 404
    on a read after search skips that object, and what was already listed stays listed."""
    found = _Walk(up)
    for result in _search(up, "page"):
        if not result.get("in_trash"):
            found.page(result.get("id"))
    for result in _search(up, "data_source"):
        found.source(result.get("id"))
    while found.todo:
        for block in _flat(children(up, found.todo.popleft()) or []):
            if block.get("type") == "child_page":
                found.child_page(block.get("id"))
            elif block.get("type") == "child_database":
                found.database(block.get("id"))
    return frozenset(found.pages)


def fetch(up: Upstream, item: str) -> dict[str, Any]:
    """One page's content as `content_digest` reads it: its properties, parent and trash
    flag and its blocks as `children` nests them. A page the upstream refuses reads
    `{"unreadable": true}`, which never equals a page that was read."""
    status, page = up.ask("GET", f"/v1/pages/{item}")
    if status in _REFUSED:
        return {"unreadable": True}
    return {
        "properties": page.get("properties"),
        "parent": page.get("parent"),
        "in_trash": page.get("in_trash"),
        "blocks": children(up, item),
    }


def run_epoch(up: Upstream, truth: GroundTruth, person: str, epoch: str) -> Epoch:
    """The walk, then before the revocation the invariant item's content for an invariant
    person, and after it the revoked item's open: the same calls in a recording and in a
    replay."""
    listed = walk(up)
    if epoch == "e1":
        return Epoch(listed, opened=_open(up, truth.revoked.item))
    if person in truth.invariant.persons:
        return Epoch(listed, content=fetch(up, truth.invariant.item))
    return Epoch(listed)


def content_digest(content: Any) -> str:
    """SHA-256 of the canonical JSON of a page's content as `fetch` reads it. `fetch` keeps
    only each listing's results, so a cursor or request id, which may differ per
    credential, never counts, while a property's own `has_more` (a cut relation) does.
    This is stricter than the text Loom stores: the safe direction."""
    return hashlib.sha256(_canonical(content).encode()).hexdigest()


_ABSENT = object()


def differing(first: Any, second: Any, path: str = "$") -> Iterator[str]:
    """The JSON paths at which two contents differ, never their values."""
    if isinstance(first, dict) and isinstance(second, dict):
        for key in sorted(first.keys() | second.keys()):
            yield from differing(first.get(key, _ABSENT), second.get(key, _ABSENT), f"{path}.{key}")
    elif isinstance(first, list) and isinstance(second, list):
        for n in range(max(len(first), len(second))):
            yield from differing(
                first[n] if n < len(first) else _ABSENT,
                second[n] if n < len(second) else _ABSENT,
                f"{path}[{n}]",
            )
    elif first != second:
        yield path


class Replay(httpx.MockTransport):
    """Answers each request with the recorded exchange of the same method, path, sorted
    query and canonical body, the first recorded when several match, and raises
    `FixtureMiss` for any other."""

    def __init__(self, directory: Path) -> None:
        self.answers: dict[str, dict[str, Any]] = {}
        for path in sorted(directory.glob("*.json")):
            exchange = json.loads(path.read_text(encoding="utf-8"))
            self.answers.setdefault(_canonical(exchange["request"]), exchange["response"])
        super().__init__(self._answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        sent: dict[str, Any] = {
            "method": request.method,
            "path": request.url.path,
            "query": dict(request.url.params),
        }
        if request.content:
            sent["body"] = json.loads(request.content)
        response = self.answers.get(_canonical(sent))
        if response is None:
            raise FixtureMiss(f"no recorded exchange answers {request.method} {request.url.path}")
        return httpx.Response(response["status"], json=response["body"])


def api_client(transport: httpx.BaseTransport | None, token: str = "") -> httpx.Client:
    """A client of the store's API under one person's token; a replay sends none."""
    headers = {"Notion-Version": API_VERSION}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.Client(base_url=_API, headers=headers, transport=transport, timeout=_TIMEOUT_S)


def load_truth(path: Path) -> GroundTruth:
    """The ground truth a file holds, refused naming its shape or its first problem."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise Refused(f"{path} cannot be read") from None
    try:
        raw = json.loads(text)
    except ValueError:
        raise TruthRefused("shape") from None
    truth = GroundTruth.from_json(raw)
    if problems := truth.problems():
        raise TruthRefused(problems[0])
    return truth


class _Tape:
    """Writes each exchange of one person's epoch to its own file and reports progress on
    standard error."""

    def __init__(self, directory: Path, person: str, epoch: str) -> None:
        self.directory, self.person, self.epoch = directory, person, epoch
        self.count = 0

    def __call__(self, exchange: dict[str, Any]) -> None:
        self.count += 1
        write_json(self.directory / f"{self.count:04d}.json", exchange)
        print(f"{self.person} {self.epoch}: {self.count} requests", file=sys.stderr)


def _token(person: str, path: Path) -> str:
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        raise Refused(f"the token file of {person} cannot be read") from None
    if not _TOKEN.fullmatch(token):
        raise Refused(f"the token file of {person} holds no token")
    return token


def _check_e0(truth: GroundTruth, names: list[str], raw_out: Path) -> None:
    missing = sorted(truth.opens.keys() - set(names))
    unknown = sorted(set(names) - truth.opens.keys())
    if missing or unknown or len(set(names)) != len(names):
        raise Refused(
            "e0 takes one --person for each person of the ground truth's opens"
            f" (missing: {', '.join(missing) or '-'}; unknown: {', '.join(unknown) or '-'})"
        )
    named = frozenset[str]().union(*truth.opens.values())
    if bad := sorted(value for value in named if not _ID.fullmatch(value)):
        raise Refused(f"the ground truth writes {bad[0]}, not an id in the store's dashed form")
    if (raw_out / "ground_truth.json").exists():
        raise Refused(f"{raw_out} already holds ground_truth.json: one directory per e0 run")


def _truth_for(
    epoch: str, names: list[str], raw_out: Path, ground_truth: Path | None
) -> GroundTruth:
    """The run's ground truth, checked before its first request so a bad file never costs a
    paced walk."""
    if raw_out.is_relative_to(_REPO):
        raise Refused("--raw-out is inside the repository; a raw recording is never committed")
    if epoch == "e0":
        if ground_truth is None:
            raise Refused("--epoch e0 needs --ground-truth")
        truth = load_truth(ground_truth)
        _check_e0(truth, names, raw_out)
        return truth
    if ground_truth is not None:
        raise Refused("--epoch e1 reads the ground truth its e0 run copied; drop --ground-truth")
    if not (raw_out / "ground_truth.json").is_file():
        raise Refused("run --epoch e0 into this directory first")
    truth = load_truth(raw_out / "ground_truth.json")
    if names != [truth.revoked.person]:
        raise Refused(f"--epoch e1 takes one --person, the revoked person {truth.revoked.person}")
    return truth


def record(
    epoch: str,
    persons: Sequence[tuple[str, Path]],
    raw_out: Path,
    ground_truth: Path | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Record each person's epoch under that person's own token into `raw_out`."""
    raw_out = raw_out.resolve()
    names = [name for name, _ in persons]
    truth = _truth_for(epoch, names, raw_out, ground_truth)
    directories = [raw_out / "persons" / name / epoch for name in names]
    # A stopped run leaves the directories of the persons it reached behind.
    if held := [str(directory) for directory in directories if directory.exists()]:
        raise Refused(f"remove {', '.join(held)} to record {epoch} again: a run recorded there")
    tokens = {name: _token(name, path) for name, path in persons}
    # Read before the walks and written after them, so a stopped e0 run leaves no ground
    # truth an e1 run would record against.
    truth_bytes = None if ground_truth is None else ground_truth.read_bytes()
    for n, (name, directory) in enumerate(zip(names, directories, strict=True)):
        if n:
            sleep(PACE_S)  # the pace holds across persons too
        tape = _Tape(directory, name, epoch)
        with api_client(transport, tokens[name]) as client:
            run_epoch(Upstream(client, pace_s=PACE_S, sleep=sleep, keep=tape), truth, name, epoch)
    if truth_bytes is not None:
        raw_out.mkdir(parents=True, exist_ok=True)
        (raw_out / "ground_truth.json").write_bytes(truth_bytes)


# Any run that may spell an id, checked once the map has run: what it finds must be mapped.
_LOOSE_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-?[0-9a-fA-F]{4}){3}-?[0-9a-fA-F]{12}")
_ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_DOMAIN = re.compile(r"@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
_SIGNED = re.compile(r"x-amz-|signature=", re.IGNORECASE)
# Objects whose own `url` and `public_url` address them.
_URL_OWNERS = frozenset({"page", "database", "data_source"})


class _Neutral:
    """One map over a whole raw tree: every upstream id, address, user name and link gets a
    neutral value, the same wherever it recurs, so an id is one value across persons,
    epochs and the ground truth. It is held in memory only. Text content is kept: the
    workspace holds synthetic pages only."""

    def __init__(self) -> None:
        self._ids: dict[str, str] = {}
        self._addresses: dict[str, str] = {}
        self._users: dict[str, str] = {}  # a user's id, without its dashes -> neutral name
        self._links: dict[str, str] = {}
        self._produced: set[str] = set()  # each neutral id, without its dashes
        # A user's own name -> the pattern no output may match: the name as a word, in any
        # case, so a short name inside a longer word, such as a `path` key, is not the name.
        self._names: dict[str, re.Pattern[str]] = {}

    def _uuid(self, match: re.Match[str]) -> str:
        key = match.group(0).replace("-", "").lower()
        if key not in self._ids:
            neutral = uuid5(NAMESPACE_URL, f"person-listing/{len(self._ids) + 1}")
            self._ids[key] = str(neutral)
            self._produced.add(neutral.hex)
        dashed = self._ids[key]
        return dashed if match.group(1) else dashed.replace("-", "")

    def _address(self, match: re.Match[str]) -> str:
        found = match.group(0).lower()
        return self._addresses.setdefault(found, f"user-{len(self._addresses) + 1}@example.test")

    def _link(self, value: str, host: str) -> str:
        return self._links.setdefault(value, f"https://{host}/{len(self._links) + 1}")

    def _user(self, user: dict[str, Any]) -> str:
        """A user's neutral name, keyed by the user's id, so the user's own `name` and the
        text of a mention of them take the same one."""
        if isinstance(name := user.get("name"), str) and name and name not in self._names:
            self._names[name] = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.IGNORECASE)
        key = str(user.get("id")).replace("-", "").lower()
        return self._users.setdefault(key, f"user-{len(self._users) + 1}")

    def text(self, value: str) -> str:
        return _ADDRESS.sub(self._address, UUID_RE.sub(self._uuid, value))

    def scrub(self, value: Any, under: str = "") -> Any:
        """`value` with every upstream value replaced; `under` is the key that holds it."""
        if isinstance(value, list):
            return [self.scrub(item, under) for item in value]
        if isinstance(value, str):
            return self.text(value)
        if not isinstance(value, dict):
            return value
        # A file object's URL is signed and differs per request for one file: blanked.
        signed = under == "file" or "expiry_time" in value
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key == "avatar_url" or (signed and key == "expiry_time"):
                continue
            if key in ("url", "public_url") and isinstance(item, str):
                out[key] = "" if signed and key == "url" else self._url(value, item, under)
            elif (key == "href" or key.endswith("_url")) and isinstance(item, str):
                # A link; a text link repeats its `link.url` in `href`, which maps alike.
                out[key] = self._link(item, "pages.example.test")
            elif key == "name" and value.get("object") == "user" and isinstance(item, str):
                out[key] = self._user(value)
            elif key == "plain_text" and (user := _mentioned(value)) is not None:
                out[key] = f"@{self._user(user)}"  # a mention's text repeats the user's name
            else:
                out[self.text(key)] = self.scrub(item, key)
        return out

    def _url(self, holder: dict[str, Any], value: str, under: str) -> str:
        """An object's own URL follows its id; any other URL, such as a URL property's value
        beside the property's id, is a link, so two values stay two."""
        if under == "external":
            return self._link(value, "files.example.test")
        if holder.get("object") in _URL_OWNERS and isinstance(owner := holder.get("id"), str):
            return f"https://pages.example.test/{self.text(owner)}"
        return self._link(value, "pages.example.test")

    def held(self, value: Any) -> str | None:
        """What a scrubbed value still holds that the map did not produce, named by kind."""
        if isinstance(value, dict):
            if "expiry_time" in value:
                return "an expiry_time"
            found = (self.held(key) or self.held(item) for key, item in value.items())
            return next((reason for reason in found if reason), None)
        if isinstance(value, list):
            return next((r for r in (self.held(item) for item in value) if r), None)
        if not isinstance(value, str):
            return None
        loose = (found.replace("-", "").lower() for found in _LOOSE_UUID.findall(value))
        if any(key not in self._produced for key in loose):
            return "an id the map did not produce"
        if any(domain.lower() != "example.test" for domain in _DOMAIN.findall(value)):
            return "an address outside example.test"
        if any(name.search(value) for name in self._names.values()):
            return "a user's name"
        if _SIGNED.search(value):
            return "a signed URL query"
        return None


def _mentioned(value: dict[str, Any]) -> dict[str, Any] | None:
    """The user a rich text mention names, or None for any other value."""
    mention = _dict(value.get("mention"))
    user = mention.get("user")
    return user if mention.get("type") == "user" and isinstance(user, dict) else None


def neutralize(directory: Path, out: Path) -> None:
    """Rewrite every JSON file of a raw tree into `out` with one map, over sorted file paths
    so the map is the same on every run. Nothing is written while any value still holds a
    UUID the map did not produce, an address outside example.test, a user's name, a signed
    URL query or an `expiry_time`."""
    if not (directory / "ground_truth.json").is_file():
        raise Refused(f"{directory} holds no recording")
    if out.exists() and any(out.iterdir()):
        raise Refused(f"{out} is not empty")
    files = sorted(
        directory.rglob("*.json"), key=lambda path: path.relative_to(directory).as_posix()
    )
    trees: dict[Path, Any] = {}
    for path in files:
        try:
            trees[path.relative_to(directory)] = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            raise Refused(f"{path} is not JSON; nothing was written") from None
    neutral = _Neutral()
    scrubbed = {relative: neutral.scrub(tree) for relative, tree in trees.items()}
    for relative, tree in scrubbed.items():
        if reason := neutral.held(tree):
            raise Refused(f"{relative} still holds {reason}; nothing was written")
    for relative, tree in scrubbed.items():
        write_json(out / relative, tree)


def _replay(directory: Path, truth: GroundTruth, person: str, epoch: str) -> Epoch:
    with api_client(Replay(directory / "persons" / person / epoch)) as client:
        return run_epoch(Upstream(client), truth, person, epoch)


def judge_set(directory: Path) -> tuple[Verdict, dict[str, Epoch]]:
    """Replay a set's recordings through the same walk and fetches, judge them, and return
    each person's first epoch beside the verdict."""
    truth = load_truth(directory / "ground_truth.json")
    epochs = {person: _replay(directory, truth, person, "e0") for person in sorted(truth.opens)}
    revoked = _replay(directory, truth, truth.revoked.person, "e1")
    observations = [
        PersonObservation(
            person,
            epoch.listed,
            # Search is not an inventory of what a credential can open, so no walk of this
            # kind ends complete and no walk with an injected page error runs.
            complete=False,
            complete_after_error=False,
            listed_after=revoked.listed if person == truth.revoked.person else None,
            opened_after=revoked.opened if person == truth.revoked.person else None,
            digests={}
            if epoch.content is None
            else {truth.invariant.item: content_digest(epoch.content)},
        )
        for person, epoch in epochs.items()
    ]
    return judge(truth, observations), epochs


def _report(directory: Path, *, as_json: bool, write: bool) -> int:
    verdict, epochs = judge_set(directory)
    shape = asdict(verdict)
    if write:
        write_json(directory / "verdict.json", shape)
    if as_json:
        print(json.dumps(shape))
    else:
        print(f"person_listing notion {verdict.outcome} {verdict.reason}".rstrip())
        print(f"enumeration complete: {'yes' if verdict.enumeration_complete else 'no'}")
        listed = (f"{person} {len(epoch.listed)} listed" for person, epoch in epochs.items())
        print(f"persons: {', '.join(listed)}")
        if verdict.rule == "content_differs":
            first, second = (e.content for e in epochs.values() if e.content is not None)
            for path in differing(first, second):
                print(f"differs at {path}")
    return 0 if verdict.outcome == "proven" else 1


def _person(value: str) -> tuple[str, Path]:
    name, _, path = value.partition("=")
    if not name or not path:
        raise argparse.ArgumentTypeError("a person is NAME=TOKEN_FILE")
    return name, Path(path)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Record, neutralize and judge per-person listings of the notion kind."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("record", help="record each person's listing and fetches")
    rec.add_argument("--kind", required=True, choices=["notion"])
    rec.add_argument("--epoch", required=True, choices=["e0", "e1"])
    rec.add_argument("--ground-truth", type=Path)
    rec.add_argument(
        "--person", required=True, action="append", type=_person, metavar="NAME=TOKEN_FILE"
    )
    rec.add_argument("--raw-out", required=True, type=Path)
    neu = commands.add_parser("neutralize", help="rewrite a raw tree with neutral values")
    neu.add_argument("directory", type=Path)
    neu.add_argument("--out", required=True, type=Path)
    jud = commands.add_parser("judge", help="replay a set and print its verdict")
    jud.add_argument("set", type=Path)
    jud.add_argument(
        "--json", action="store_true", help="print the verdict as verdict.json holds it"
    )
    jud.add_argument("--write", action="store_true", help="write verdict.json into the set")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "record":
            record(
                args.epoch,
                args.person,
                args.raw_out,
                args.ground_truth,
                transport=transport,
                sleep=sleep,
            )
        elif args.command == "neutralize":
            neutralize(args.directory, args.out)
        else:
            return _report(args.set, as_json=args.json, write=args.write)
    except Refused as e:
        print(f"record_person_listing: {e}", file=sys.stderr)
        return 2
    except TruthRefused as e:
        print(f"record_person_listing: refused by the rule {e.rule}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
