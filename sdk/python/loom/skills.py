"""Read a skill folder from disk as the files `skill.check` takes, and write a revision
the server answered to a folder.

    files = read_folder("skills/deploy-notes")
    report = await agent.call("skill.check", files=files)
    files.left_out        # what was not sent: ".git/", "__MACOSX/", ".DS_Store"

A skill folder holds a `SKILL.md` and text files beside it. `read_folder` sends
regular files only, each opened without following a link. A path with a segment that
starts with `.`, and a `__MACOSX` folder, is left out and listed. A link, a file that is
not a regular file, a path that resolves outside the folder and a file that is not
UTF-8 raise `FolderError`, which names the path: nothing is sent in its place.

    answer = await agent.call("skill.get", name="deploy-notes", include_files=True)
    lock = write_skill(answer, "skills", server=agent.transport.base_url)
    edited("skills/deploy-notes", lock)       # the files against the lock
    served_state(lock, row)                   # the lock against a row of `skill.list`

`write_skill` writes the answered revision to `<to>/<name>/` beside a lock file,
`.loom-skill.json`, which records the server, the skill, the revision and the hash of
the files as stored and as written. Every check runs before a byte is written: the
files hash to the answer's `content_sha256`, every path can name a file of a folder,
and the place holds no link and no folder that another pull or a person wrote. The
files are created without following a link and never marked executable, in a folder
beside their place that only this user can enter, and moved into place whole.
`write_skill` installs nothing and writes no setting of a host.

The server holds the package rules (`skill.check` answers them); this module reads and
writes files, and parses none.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import shutil
import stat
import tempfile
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from loom._address import server_shown
from loom.credentials import same_server

__all__ = [
    "BEHIND",
    "CURRENT",
    "LOCK_FILE",
    "NAMESPACE_TOKEN",
    "NOT_SERVED",
    "FolderError",
    "FolderFiles",
    "Lock",
    "PullError",
    "content_sha256",
    "edited",
    "path_fault",
    "read_folder",
    "read_lock",
    "served_state",
    "write_skill",
]

# Folders an archive tool adds beside the files it packed.
_ARCHIVE_DIRS = frozenset({"__MACOSX"})
_SKILL_FILE = "SKILL.md"
# The one reserved token of a skill's text: the namespace that holds the skill. The
# server stores and serves it as written; tests/unit/test_sdk_skill_pull.py holds this
# name to the server's.
NAMESPACE_TOKEN = "{{loom.skill_namespace}}"
# A dot path: `read_folder` never sends it.
LOCK_FILE = ".loom-skill.json"
# A lock of another format is refused, never guessed at.
_LOCK_FORMAT = 1
# The states of a revision an administrator published: its bytes were reviewed.
_REVIEWED = frozenset({"published", "superseded", "withdrawn"})
# Where the folder a pull replaces waits inside the staging folder. No skill has the
# name: a path segment that starts with `.` is refused.
_PREVIOUS = ".previous"
# What `served_state` answers.
CURRENT, BEHIND, NOT_SERVED = "current", "behind", "no longer served"


class FolderError(ValueError):
    """A skill folder that cannot be sent as it is; the message names the path."""


class PullError(ValueError):
    """A revision that is not written to a folder; the message says why. Nothing was
    written."""


class FolderFiles(list[dict[str, str]]):
    """The folder's files as `{"path", "text"}`, sorted by the path's UTF-8 bytes, with
    `left_out`: the paths that were not read (a folder ends in `/`)."""

    left_out: list[str]

    def __init__(self) -> None:
        super().__init__()
        self.left_out = []


@dataclass(frozen=True)
class Lock:
    """What `.loom-skill.json` records of a pulled folder. It holds no credential."""

    # The server the revision was read from: scheme, host, port and path.
    server: str
    namespace: str
    name: str
    revision: int
    # The hash of the revision's files as the server stores them.
    content_sha256: str
    # The hash of the files as written: the same, unless the token was replaced.
    written_sha256: str
    # Whether `{{loom.skill_namespace}}` was replaced with the namespace's name.
    token_replaced: bool
    # The revision's state when it was pulled.
    revision_state: str

    @property
    def reviewed(self) -> bool:
        """Whether an administrator had published the revision when it was pulled."""
        return self.revision_state in _REVIEWED

    def as_json(self) -> dict[str, Any]:
        return {"format": _LOCK_FORMAT, **asdict(self)}


_LOCK_FIELDS: dict[str, type] = {
    "server": str,
    "namespace": str,
    "name": str,
    "revision": int,
    "content_sha256": str,
    "written_sha256": str,
    "token_replaced": bool,
    "revision_state": str,
}


def _bytes(full: Path, rel: str) -> bytes:
    # `O_NONBLOCK` and `O_NOFOLLOW` are Unix flags: where the platform has no
    # `O_NOFOLLOW`, the listing and the caller's check are what refuse a link. `O_BINARY`
    # is where an open is otherwise in text mode, which does not return the file's bytes.
    flags = os.O_RDONLY
    for name in ("O_NONBLOCK", "O_NOFOLLOW", "O_BINARY"):
        flags |= getattr(os, name, 0)
    try:
        fd = os.open(full, flags)
    except OSError as e:
        raise FolderError(f"{rel}: cannot be opened without following a link") from e
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise FolderError(f"{rel}: not a regular file")
        return f.read()


def _read(full: Path, rel: str, root: Path) -> str:
    if not full.resolve().is_relative_to(root):
        raise FolderError(f"{rel}: resolves outside the folder")
    try:
        return _bytes(full, rel).decode("utf-8")
    except UnicodeDecodeError as e:
        raise FolderError(f"{rel}: not UTF-8 text") from e


def _walk(directory: Path, prefix: str, root: Path, out: FolderFiles) -> None:
    with os.scandir(directory) as entries:
        for entry in sorted(entries, key=lambda e: e.name):
            rel = prefix + entry.name
            try:
                rel.encode("utf-8")
            except UnicodeEncodeError as e:
                raise FolderError(f"{rel!r}: the file name is not valid Unicode") from e
            is_dir = entry.is_dir(follow_symlinks=False)
            if entry.name.startswith(".") or (is_dir and entry.name in _ARCHIVE_DIRS):
                out.left_out.append(rel + "/" if is_dir else rel)
            elif entry.is_symlink():
                raise FolderError(f"{rel}: a link; a skill folder holds regular files only")
            elif is_dir:
                _walk(Path(entry.path), rel + "/", root, out)
            elif entry.is_file(follow_symlinks=False):
                out.append({"path": rel, "text": _read(Path(entry.path), rel, root)})
            else:
                raise FolderError(f"{rel}: not a regular file")


def _files(path: str | os.PathLike[str]) -> FolderFiles:
    """The folder's files, whatever its lock records."""
    root = Path(path).resolve()
    if not root.is_dir():
        raise FolderError(f"{path}: not a folder")
    out = FolderFiles()
    _walk(root, "", root, out)
    out.sort(key=lambda f: f["path"].encode("utf-8"))
    out.left_out.sort()
    return out


def read_folder(path: str | os.PathLike[str]) -> FolderFiles:
    """The files of the skill folder at `path`, ready for `skill.check`. A pulled copy
    whose namespace token was replaced raises `FolderError`: its text is not the stored
    text, so it is not checked, compared or saved as the skill's."""
    lock = read_lock(path) if Path(path).is_dir() else None
    if lock is not None and lock.token_replaced:
        raise FolderError(
            f"{path}: a pulled copy of {lock.namespace}/{lock.name} with the namespace token "
            "replaced, which is not the stored text; `loom skill pull --raw` writes the "
            "copy to edit"
        )
    return _files(path)


def _utf8(text: str) -> bytes:
    # As the server hashes: a lone surrogate has no UTF-8 form, and still needs bytes.
    return text.encode("utf-8", "surrogatepass")


def content_sha256(files: Iterable[Mapping[str, str]]) -> str:
    """The content hash of `files`, each `{"path", "text"}`, as the server computes it:
    SHA-256 of the manifest that holds one line per file, `<sha256 of the file's UTF-8
    bytes>  <path>\\n`, sorted by the path's UTF-8 bytes."""
    lines = sorted((_utf8(f["path"]), hashlib.sha256(_utf8(f["text"])).hexdigest()) for f in files)
    manifest = b"".join(digest.encode() + b"  " + path + b"\n" for path, digest in lines)
    return hashlib.sha256(manifest).hexdigest()


def path_fault(path: str) -> str:
    """Why `path` cannot name a file a pull writes, '' when it can: the server's rule
    for a package's paths, a segment that starts with `.` (the lock is one), and a
    drive, which leaves the folder where a path is joined on Windows."""
    if not path:
        return "the path is empty"
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in path):
        return "the path holds a control character"
    if "\\" in path:
        return "the path holds a backslash"
    if path.startswith("/"):
        return "the path is absolute"
    segments = path.split("/")
    if "" in segments:
        return "the path holds an empty segment"
    if ".." in segments:
        return "the path holds a `..` segment"
    if any(s.startswith(".") for s in segments):
        return "a segment of the path starts with `.`"
    if any(ntpath.splitdrive(s)[0] for s in segments):
        return "a segment of the path names a drive"
    return ""


def _paths_fault(paths: Sequence[str]) -> str:
    """Why `paths` cannot be the files of one folder, '' when they can."""
    folded: set[str] = set()
    for path in paths:
        fault = path_fault(path)
        if fault:
            return f"{path}: {fault}"
        key = unicodedata.normalize("NFC", path).casefold()
        if key in folded:
            return f"{path}: another path is equal to it after NFC and case folding"
        folded.add(key)
    for path in paths:
        segments = unicodedata.normalize("NFC", path).casefold().split("/")
        if any("/".join(segments[:n]) in folded for n in range(1, len(segments))):
            return f"{path}: another path names a file where this one needs a folder"
    return ""


def read_lock(folder: str | os.PathLike[str]) -> Lock | None:
    """The lock of the pulled folder at `folder`; None when it holds none. A lock that
    is a link, is not JSON or has a format this build does not know raises
    `FolderError`."""
    path = Path(folder) / LOCK_FILE
    if not os.path.lexists(path):
        return None
    raw = _bytes(path, str(path))
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise FolderError(f"{path}: not a lock file") from e
    number = data.get("format") if isinstance(data, dict) else None
    if type(number) is not int or number != _LOCK_FORMAT:
        raise FolderError(
            f"{path}: lock format {number!r}; this command reads format {_LOCK_FORMAT}"
        )
    fields = {key: value for key, value in data.items() if key != "format"}
    if set(fields) != set(_LOCK_FIELDS) or any(
        type(fields[key]) is not kind for key, kind in _LOCK_FIELDS.items()
    ):
        raise FolderError(f"{path}: not a lock file of format {_LOCK_FORMAT}")
    return Lock(**fields)


def edited(folder: str | os.PathLike[str], lock: Lock) -> bool:
    """Whether the files of the pulled folder at `folder` differ from the ones its lock
    records. A folder that cannot be read as a skill folder differs."""
    try:
        return content_sha256(_files(folder)) != lock.written_sha256
    except (FolderError, OSError):
        return True


def served_state(lock: Lock, row: Mapping[str, Any] | None) -> str:
    """The lock against the row `skill.list` answers for its skill: `CURRENT` when the
    published revision and its hash are the lock's, `BEHIND` when they are not, and
    `NOT_SERVED` when the listing holds no published revision of the skill (`row` is
    None): archived, deleted or no longer readable, which the listing does not tell
    apart."""
    if row is None or not row.get("published_revision"):
        return NOT_SERVED
    same = (
        row.get("published_revision") == lock.revision
        and row.get("content_sha256") == lock.content_sha256
    )
    return CURRENT if same else BEHIND


def _address(server: str) -> str:
    """`server` as a lock records it: scheme, host, port and path, with no
    `user:password@`, query or fragment, where a credential can ride."""
    try:
        url = httpx.URL(server)
    except httpx.InvalidURL as e:
        raise PullError("the server's address is not a URL") from e
    if url.scheme not in ("http", "https") or not url.host:
        raise PullError("the server's address is not an http(s) URL with a host")
    return str(url.copy_with(userinfo=b"", query=None, fragment=None)).rstrip("/")


def _same_server(a: str, b: str) -> bool:
    try:
        return same_server(a, b)
    except (httpx.InvalidURL, ValueError):
        return False


def _answered_files(answer: Mapping[str, Any]) -> list[dict[str, str]]:
    """The files of the revision a read with `include_files` answered: `SKILL.md`, then
    the files beside it, served or not."""
    content = answer.get("content") or answer.get("unserved_content")
    if not isinstance(content, str) or not content:
        raise PullError(f"the answer holds no {_SKILL_FILE}")
    files = [{"path": _SKILL_FILE, "text": content}]
    for entry in answer.get("files") or answer.get("unserved_files") or []:
        path = entry.get("path") if isinstance(entry, Mapping) else None
        text = entry.get("text") if isinstance(entry, Mapping) else None
        if not isinstance(path, str) or not isinstance(text, str):
            raise PullError("the answer holds a file with no path or no text")
        files.append({"path": path, "text": text})
    return files


def _check_place(target: Path, paths: Sequence[str], lock: Lock, force: bool) -> None:
    """Refuse a folder at `target` that this pull does not replace. A link where the
    folder or one of its files goes, and a lock that cannot be read, refuse with
    `force` too."""
    if not os.path.lexists(target):
        return
    if target.is_symlink() or not target.is_dir():
        raise PullError(f"{target}: a link or a file where the skill's folder goes")
    for path in (LOCK_FILE, *paths):
        at = target
        for segment in path.split("/"):
            at = at / segment
            if at.is_symlink():
                raise PullError(f"{at}: a link where a file of the skill goes")
    try:
        held = read_lock(target)
    except FolderError as e:
        raise PullError(str(e)) from e
    if force:
        return
    if held is None:
        raise PullError(f"{target}: holds no {LOCK_FILE}, so no pull wrote it; `force` replaces it")
    if (held.namespace, held.name) != (lock.namespace, lock.name) or not _same_server(
        held.server, lock.server
    ):
        raise PullError(
            f"{target}: holds {held.namespace}/{held.name} pulled from "
            f"{server_shown(held.server)}; `force` replaces it"
        )
    if edited(target, held):
        raise PullError(f"{target}: its files differ from the ones pulled; `force` replaces them")


def _create(path: Path, data: bytes) -> None:
    """Create the file at `path` with `data`: through no link, over no file, and never
    executable."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    for name in ("O_NOFOLLOW", "O_BINARY"):
        flags |= getattr(os, name, 0)
    with os.fdopen(os.open(path, flags, 0o644), "wb") as f:
        f.write(data)


def _replace(root: Path, name: str, files: Sequence[tuple[str, bytes]], lock: Lock) -> None:
    """Write the folder inside a new folder beside its place that only this user can
    enter, then move it into place: a pull that stops midway leaves what was there."""
    staging = Path(tempfile.mkdtemp(prefix=".loom-skill-", dir=root))
    stranded = False
    try:
        new = staging / name
        new.mkdir()
        made = {new}
        for path, data in files:
            *folders, last = path.split("/")
            at = new
            for segment in folders:
                at = at / segment
                if at not in made:
                    at.mkdir()
                    made.add(at)
            _create(at / last, data)
        _create(new / LOCK_FILE, (json.dumps(lock.as_json(), indent=2) + "\n").encode())
        target, previous = root / name, staging / _PREVIOUS
        # From the first move to the second, the staging folder holds the only copy of
        # what was there: an interrupt as a move returns must not remove it.
        stranded = True
        try:
            if os.path.lexists(target):
                os.rename(target, previous)
            os.rename(new, target)
            stranded = False
        except BaseException:
            # Put back what was there. Where that fails too, the staging folder is
            # left in place.
            if os.path.lexists(previous) and not os.path.lexists(target):
                os.rename(previous, target)
            stranded = False
            raise
    finally:
        if not stranded:
            shutil.rmtree(staging, ignore_errors=True)


def write_skill(
    answer: Mapping[str, Any],
    to: str | os.PathLike[str],
    *,
    server: str,
    raw: bool = False,
    unreviewed: bool = False,
    force: bool = False,
) -> Lock:
    """Write the revision `skill.get` answered with `include_files` to `<to>/<name>/`
    and return the lock written beside its files. `server` is the address the answer
    came from.

    The namespace token is replaced with the namespace the answer's `binding` names,
    because a host that reads a folder is given no notice of what the token means;
    `raw` writes the stored bytes. A revision that was never published is refused
    without `unreviewed`. A folder at `<to>/<name>/` is replaced when its lock names
    this server and skill and its files are the ones pulled; `force` replaces any other
    folder. Every refusal raises `PullError` before anything is written."""
    if not answer.get("found"):
        raise PullError("no such skill or revision")
    namespace, name = str(answer.get("namespace") or ""), str(answer.get("name") or "")
    revision = answer.get("revision")
    if type(revision) is not int or revision < 1:
        raise PullError(f"no revision of {namespace}/{name} is published")
    state = str(answer.get("revision_state") or "")
    if state not in _REVIEWED and not unreviewed:
        raise PullError(
            f"revision {revision} of {namespace}/{name} is {state or 'in no state'}: not "
            "reviewed, and written only with `unreviewed`"
        )
    binding = answer.get("binding")
    holder = binding.get("namespace") if isinstance(binding, Mapping) else None
    if not isinstance(holder, str) or not holder:
        raise PullError("the answer has no `binding`: it does not say what the token names")
    files = _answered_files(answer)
    fault = path_fault(name) or ("it holds a `/`" if "/" in name else "")
    if fault:
        raise PullError(f"the skill's name cannot name a folder: {fault}")
    fault = _paths_fault([f["path"] for f in files])
    if fault:
        raise PullError(fault)
    stored = content_sha256(files)
    if stored != answer.get("content_sha256"):
        raise PullError(
            "the files answered do not hash to the answer's content_sha256: they are not "
            "the revision's files"
        )
    if not raw:
        files = [{**f, "text": f["text"].replace(NAMESPACE_TOKEN, holder)} for f in files]
    try:
        data = [(f["path"], f["text"].encode("utf-8")) for f in files]
    except UnicodeEncodeError as e:
        raise PullError("a file's text is not UTF-8") from e
    written = content_sha256(files)
    lock = Lock(
        server=_address(server),
        namespace=namespace,
        name=name,
        revision=revision,
        content_sha256=stored,
        written_sha256=written,
        token_replaced=written != stored,
        revision_state=state,
    )
    root = Path(to)
    if not root.is_dir():
        raise PullError(f"{to}: not a folder")
    _check_place(root / name, [path for path, _ in data], lock, force)
    _replace(root, name, data, lock)
    return lock
