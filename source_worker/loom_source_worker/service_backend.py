"""The backend of a worker an operator runs as a service.

A profile is a JSON file the operator mounts: `{"reader": <name>, ...}`, where the
other keys are that reader's configuration. Its digest is the SHA-256 of its canonical
JSON, the `profile_digest` an administrator approves when assigning a source, and the
worker claims only a source whose digest it holds. What a reader reaches comes from its
profile alone: the claim names no address, root or credential. A credential is a file
the profile names, read before each request and sent only to the profile's `origin`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

from ._startup import read_file, read_token, unique_pairs
from ._syntax import https_origin, loopback_http_origin
from .mapping import canonical
from .readers.sitemap import SitemapSite
from .readers.table import TableSource
from .sync_binding import SyncBinding
from .sync_types import ReaderError, SourceReader

# The profiles one claim names at most, and the reader names.
MAX_PROFILES = 64
MAX_READERS = 16
_PROFILE_BYTES = 1024 * 1024
# A reader's name, as an assignment may spell it.
_READER = re.compile(r"[a-z][a-z0-9_]{0,31}")


class Upstream:
    """The one way a profile's credential leaves the worker: a GET of a path at the
    profile's origin. The credential file is read before each request and sent as a
    bearer token; no redirect is followed and the process's proxy settings are not
    read, so the credential reaches no other address. A profile without a credential
    file sends none."""

    def __init__(
        self,
        origin: str,
        credential_file: Path | None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.origin = origin
        self._credential_file = credential_file
        self._client = httpx.AsyncClient(
            base_url=origin, transport=transport, follow_redirects=False, trust_env=False
        )

    @property
    def sends_credential(self) -> bool:
        """Whether the profile names a credential file."""
        return self._credential_file is not None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get(self, path: str, *, deadline: float) -> httpx.Response:
        """The answer to a GET of `path`, which starts with one `/`. `deadline` is on
        the running loop's clock, and the call ends by it. A failure raises
        `ReaderError`."""
        if not path.startswith("/") or path.startswith("//") or "\\" in path:
            raise ReaderError("protocol")
        headers = {}
        if self._credential_file is not None:
            try:
                headers["Authorization"] = f"Bearer {read_token(self._credential_file)}"
            except OSError:
                raise ReaderError("reconnect_required") from None
        left = deadline - asyncio.get_running_loop().time()
        if left <= 0:
            raise ReaderError("timeout")
        try:
            request = self._client.build_request("GET", path, headers=headers, timeout=left)
        except (httpx.InvalidURL, UnicodeError):
            # `InvalidURL`: a control character, or a path over the client's bound.
            # `UnicodeError`: a lone surrogate, which has no UTF-8 form.
            raise ReaderError("protocol") from None
        if str(request.url.copy_with(raw_path=b"/")).removesuffix("/") != self.origin:
            raise ReaderError("protocol")
        try:
            # The request's timeout bounds each read; the deadline bounds the call, so an
            # upstream that sends its answer a few bytes at a time does not hold the turn.
            async with asyncio.timeout_at(deadline):
                return await self._client.send(request)
        except (TimeoutError, httpx.TimeoutException):
            raise ReaderError("timeout") from None
        except httpx.HTTPError:
            raise ReaderError("upstream_unavailable") from None


@dataclass(frozen=True, repr=False)
class Profile:
    """One approved profile. `config` holds the reader's own keys: the file without
    `reader`, `origin` and `credential_file`. `upstream` is None for a profile that
    names no origin."""

    reader: str
    digest: str
    config: Mapping[str, Any]
    upstream: Upstream | None


class ProfileReader(Protocol):
    """One profile's reader, built when the process starts. One that holds a connection
    of its own has an `aclose`, which the backend awaits when it closes."""

    def reader(self, binding: SyncBinding) -> SourceReader:
        """The reader of one claimed source, or `ReaderError` with the code its turn
        ends on."""
        ...


# A reader a service runs: called with a profile, it answers that profile's reader or
# raises `ValueError` for a profile it does not admit.
ReaderClass = Callable[[Profile], ProfileReader]
# The readers a service runs, by the name a profile and an assignment give them.
READERS: dict[str, ReaderClass] = {"sitemap": SitemapSite, "table": TableSource}


def parse_profile(raw: bytes, *, transport: httpx.AsyncBaseTransport | None = None) -> Profile:
    """The profile `raw` holds; `ValueError` for bytes that are no profile."""
    document = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs)
    if not isinstance(document, dict):
        raise ValueError("a profile is a JSON object")
    reader, origin = document.get("reader"), document.get("origin")
    credential = document.get("credential_file")
    if not isinstance(reader, str) or not _READER.fullmatch(reader):
        raise ValueError("a profile names its reader")
    encrypted = isinstance(origin, str) and https_origin(origin)
    if origin is not None and not (
        encrypted or (isinstance(origin, str) and loopback_http_origin(origin))
    ):
        raise ValueError("a profile's origin is https, or http at a loopback address")
    # A credential file is sent as a bearer token, so never over plain text.
    if credential is not None and not (
        isinstance(credential, str) and Path(credential).is_absolute() and encrypted
    ):
        raise ValueError("a credential file is an absolute path beside an https origin")
    upstream = None
    if origin is not None:
        upstream = Upstream(
            origin, Path(credential) if credential is not None else None, transport=transport
        )
    config = {
        key: value
        for key, value in document.items()
        if key not in ("reader", "origin", "credential_file")
    }
    return Profile(reader, hashlib.sha256(canonical(document)).hexdigest(), config, upstream)


def load_profiles(directory: Path) -> dict[str, Profile]:
    """The profiles of `directory`, one a `*.json` file, by file name. A directory that
    cannot be listed raises `OSError`, a file that is no profile `ValueError` or
    `OSError`, and so do more profiles or reader names than a claim carries."""
    # `os.listdir` raises for a path that is absent, no directory or not readable; a
    # glob answers nothing for one, which would start a worker that claims nothing.
    profiles = {
        name: parse_profile(read_file(directory / name, _PROFILE_BYTES))
        for name in sorted(os.listdir(directory))
        if name.endswith(".json")
    }
    digests = {profile.digest for profile in profiles.values()}
    readers = {profile.reader for profile in profiles.values()}
    if len(digests) > MAX_PROFILES or len(readers) > MAX_READERS:
        raise ValueError("more profiles or readers than a claim names")
    return profiles


class ServiceBackend:
    """`SyncBackend` over the profiles a service holds. Each profile whose reader has a
    class in `readers` is built here, so a profile its reader does not admit raises
    `ValueError` before the first claim."""

    def __init__(
        self, profiles: Iterable[Profile], readers: Mapping[str, ReaderClass] = READERS
    ) -> None:
        self._profiles = {profile.digest: profile for profile in profiles}
        self._built = {
            digest: readers[profile.reader](profile)
            for digest, profile in self._profiles.items()
            if profile.reader in readers
        }

    @property
    def readers(self) -> list[str]:
        """The reader names a claim lists."""
        return sorted({profile.reader for profile in self._profiles.values()})

    @property
    def digests(self) -> list[str]:
        """The profile digests a claim lists."""
        return sorted(self._profiles)

    async def aclose(self) -> None:
        for built in self._built.values():
            close = getattr(built, "aclose", None)
            if close is not None:
                await close()
        for profile in self._profiles.values():
            if profile.upstream is not None:
                await profile.upstream.aclose()

    async def bind(self, binding: SyncBinding) -> SourceReader:
        profile = self._profiles.get(binding.profile_digest)
        # The source was approved on another profile, or on this one for another reader.
        if profile is None or profile.reader != binding.reader:
            raise ReaderError("mapping_changed")
        built = self._built.get(binding.profile_digest)
        if built is None:
            raise ReaderError("tool_not_allowed")
        return built.reader(binding)

    async def still_bound(self, binding: SyncBinding) -> bool:
        return binding.profile_digest in self._profiles
