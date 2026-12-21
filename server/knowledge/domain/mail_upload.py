"""Mail uploads: an `.eml` file as one message and an `.mbox` file as its messages, each read
into the `EmailMessage` the mail composer threads (`kinds/mail.py`). Pure: no I/O.

A message's text is its plain-text body. A message sent only as HTML keeps that body as
received in `body_html`, which the writer reads as text through the document extractor:
the server parses no markup itself. Attachments are named with their sizes, measured on
the encoded part without decoding it, so no attachment byte is read into a message. An
encrypted message, or one signed as an opaque blob, keeps no body; an encrypted file it
attaches is one more attachment.

This is the one mail parser in the server: the standard library's, over at most
`MAX_MBOX_MESSAGES` messages a file, decoding no attachment
(docs/architecture/document-extraction.md, "The service boundary"). The parser checks
each line against the boundary of every part around it, so a message's parse time is its
lines times how deeply its parts nest, which a bound on an upload's bytes does not bound.
A message that holds more than `MAX_MIME_CONTAINERS` multipart or message parts is
refused before it is parsed, which bounds that depth whatever the interpreter's
recursion limit, a process-wide value other work may raise.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime
from email import errors, message_from_bytes, policy
from email.message import MIMEPart
from email.utils import parsedate_to_datetime
from itertools import islice
from typing import Final

from server.knowledge.domain.kinds.mail import AUTOMATED_HEADERS, EmailAddress, EmailMessage

MAX_MBOX_MESSAGES: Final = 50_000  # not a setting: wire contract of the upload format
# not a setting: parser safety bound, the multipart and message parts one message may hold.
MAX_MIME_CONTAINERS: Final = 100
# Parts whose body is ciphertext, or signed data wrapped as an opaque blob.
_ENCRYPTED: Final = frozenset(
    {"application/pkcs7-mime", "application/x-pkcs7-mime", "multipart/encrypted"}
)
_INLINE_PGP: Final = "-----BEGIN PGP MESSAGE-----"
_MESSAGE_ID = re.compile(r"<([^<>\s]+)>")
# An mbox message starts at a line that begins `From `; mboxrd escapes a body line that
# begins with any number of `>` and then `From ` by one more `>`.
_FROM_LINE = re.compile(rb"^From ", re.MULTILINE)
_ESCAPED_FROM = re.compile(rb"^>(>*From )", re.MULTILINE)
# A Content-Type header with its folded lines, after any line break the parser splits on.
_CONTENT_TYPE = re.compile(
    rb"(?:\A|[\r\n])content-type:[^\r\n]*(?:(?:\r\n?|\n)[ \t][^\r\n]*)*", re.IGNORECASE
)
# The media types the parser reads parts within; a comment or a parameter that names one
# counts too, so no Content-Type header that opens a part is missed.
_CONTAINER = re.compile(rb"multipart|message", re.IGNORECASE)
# What the standard library's header parser raises on a malformed header, comments nested
# past the recursion limit included. An address, subject, id or date header that raises
# one reads as absent; any other header refuses its message (`_message`).
_HEADER_ERRORS = (
    errors.HeaderParseError,
    AttributeError,
    IndexError,
    RecursionError,
    TypeError,
    UnboundLocalError,
    ValueError,
)


class MailUploadInvalid(ValueError):
    """A file that is no mail Loom reads: what is wrong, after the message's place in an
    mbox file (`message 3: ...`)."""


def parse_eml(data: bytes) -> EmailMessage:
    """The one message of an `.eml` file. Its id is its Message-ID, else one derived from
    the file's bytes, so the same file always reads the same; its send time is its Date,
    which a message must hold."""
    return _message(data, "")


def parse_mbox(data: bytes) -> list[EmailMessage]:
    """Every message of an mboxrd file, in file order, each read as `parse_eml` reads one,
    except that a message without a readable Date is sent at the date of its `From ` line,
    read as UTC when it names no zone. A file of more than `MAX_MBOX_MESSAGES` messages is
    refused before any is read."""
    data = data.lstrip(b"\r\n")
    starts = [m.start() for m in islice(_FROM_LINE.finditer(data), MAX_MBOX_MESSAGES + 1)]
    if not starts or starts[0] != 0:
        raise MailUploadInvalid("an mbox file starts with a `From ` line")
    if len(starts) > MAX_MBOX_MESSAGES:
        raise MailUploadInvalid(f"more than {MAX_MBOX_MESSAGES:,} messages")
    out: list[EmailMessage] = []
    for n, (start, end) in enumerate(zip(starts, [*starts[1:], len(data)], strict=True), 1):
        separator, _, message = data[start:end].partition(b"\n")
        message = _ESCAPED_FROM.sub(rb"\1", message)
        out.append(_message(message, f"message {n}: ", _separator_date(separator)))
    return out


def _message(data: bytes, place: str, sent: datetime | None = None) -> EmailMessage:
    """One message's bytes read; `place` begins a refusal's text, and `sent` is its send
    time when its Date cannot be read. A message of more than `MAX_MIME_CONTAINERS`
    multipart or message parts is refused unparsed, and so is one with a MIME header the
    parser cannot read, whose body, attachments and encryption are then unknown."""
    if _containers(data) > MAX_MIME_CONTAINERS:
        raise MailUploadInvalid(
            f"{place}more than {MAX_MIME_CONTAINERS} multipart or message parts"
        )
    try:
        return _read(data, place, sent)
    except MailUploadInvalid:
        raise
    except RecursionError:  # a MIME header's comments nest past the recursion limit
        raise MailUploadInvalid(f"{place}a MIME header nests too deeply to read") from None
    except _HEADER_ERRORS as e:
        raise MailUploadInvalid(f"{place}a MIME header cannot be read") from e


def _containers(data: bytes) -> int:
    """How many Content-Type headers of a message's bytes may open a multipart or message
    part: never fewer than the parts that hold parts, so never less than their depth."""
    return sum(1 for header in _CONTENT_TYPE.finditer(data) if _CONTAINER.search(header[0]))


def _read(data: bytes, place: str, sent: datetime | None) -> EmailMessage:
    msg = message_from_bytes(data, policy=policy.default)
    sent_at = _sent_at(msg) or sent
    if sent_at is None:
        raise MailUploadInvalid(f"{place}Date: a readable send time is required")
    # The message itself or a part of its body: an attached `.p7m` file is listed, not read.
    encrypted = any(
        part.get_content_type() in _ENCRYPTED
        for part in _parts(msg)
        if part is msg or part.get_content_disposition() != "attachment"
    )
    body_part = None if encrypted else msg.get_body(preferencelist=("plain", "html"))
    body = _body_text(body_part) if body_part is not None else ""
    encrypted = encrypted or _INLINE_PGP in body
    body = "" if encrypted else body
    html = body if body_part is not None and body_part.get_content_subtype() == "html" else ""
    own_id = _ids(msg, "message-id")
    return EmailMessage(
        message_id=own_id[0] if own_id else f"sha256-{hashlib.sha256(data).hexdigest()[:40]}",
        conversation_id="",
        in_reply_to=next(iter(_ids(msg, "in-reply-to")), ""),
        references=_ids(msg, "references"),
        subject=" ".join(_header(msg, "subject").split()),
        sender=next(iter(_addresses(msg, "from")), EmailAddress("", "")),
        to=_addresses(msg, "to"),
        cc=_addresses(msg, "cc"),
        sent_at=sent_at,
        url="",
        body_text="" if html else body,
        headers={name: _header(msg, name) for name in AUTOMATED_HEADERS if name in msg},
        content_type=msg.get_content_type(),
        encrypted=encrypted,
        attachments=() if encrypted else _attachments(msg, body_part),
        body_html=html,
    )


def _header(msg: MIMEPart, name: str) -> str:
    try:
        value = msg[name]
    except _HEADER_ERRORS:
        return ""
    return "" if value is None else str(value)


def _ids(msg: MIMEPart, name: str) -> tuple[str, ...]:
    """The message ids a header lists, without their brackets; a bare id when it lists
    none in brackets."""
    value = _header(msg, name)
    if found := _MESSAGE_ID.findall(value):
        return tuple(found)
    bare = value.strip()
    return (bare,) if bare and not any(c.isspace() for c in bare) else ()


def _addresses(msg: MIMEPart, name: str) -> tuple[EmailAddress, ...]:
    try:
        header = msg[name]
        found = header.addresses if header is not None else ()
    except _HEADER_ERRORS:
        return ()
    return tuple(
        EmailAddress(" ".join(a.display_name.split()), a.addr_spec.lower() if a.username else "")
        for a in found
    )


def _sent_at(msg: MIMEPart) -> datetime | None:
    """The Date in UTC, one with no zone (`-0000`) read as UTC; None when it is missing
    or malformed, or falls outside the years 1 to 9999 once in UTC."""
    with suppress(*_HEADER_ERRORS, OverflowError):
        header = msg["date"]
        when: datetime | None = header.datetime if header is not None else None
        if when is not None:
            return _utc(when)
    return None


def _separator_date(line: bytes) -> datetime | None:
    """The date of an mbox `From <sender> <date>` line in UTC, as `_sent_at` reads a Date."""
    fields = line.decode("ascii", "replace").split(None, 2)
    if len(fields) == 3:
        with suppress(*_HEADER_ERRORS, OverflowError):
            return _utc(parsedate_to_datetime(fields[2]))
    return None


def _utc(when: datetime) -> datetime:
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _body_text(part: MIMEPart) -> str:
    try:
        text = str(part.get_content())
    except (LookupError, UnicodeError):  # an unknown or wrong charset
        payload = part.get_payload(decode=True)
        text = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else ""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _parts(part: MIMEPart) -> Iterator[MIMEPart]:
    """`part` and every part below it, depth first; an attached message is one part,
    never opened."""
    yield part
    if part.get_content_maintype() == "multipart":
        for child in part.iter_parts():
            yield from _parts(child)


def _attachments(msg: MIMEPart, body: MIMEPart | None) -> tuple[tuple[str, int], ...]:
    """(name, bytes) of each part other than the body that is an attachment or names a
    file."""
    found = []
    for part in _parts(msg):
        if part is body or part.get_content_maintype() == "multipart":
            continue
        if part.get_content_disposition() == "attachment" or part.get_filename():
            name = " ".join((part.get_filename() or "").split()) or "unnamed"
            found.append((name, _encoded_size(part)))
    return tuple(found)


def _encoded_size(part: MIMEPart) -> int:
    """The bytes a part holds, read from its encoded form: a base64 part's size is
    computed from its characters, never decoded."""
    raw = part.get_payload()
    if not isinstance(raw, str):  # an attached message
        try:
            return len(part.as_bytes())
        except (*_HEADER_ERRORS, LookupError, UnicodeError):
            return 0
    if part.get("content-transfer-encoding", "").strip().lower() != "base64":
        return len(raw.encode("utf-8", "surrogateescape"))
    chars = len(raw) - sum(raw.count(c) for c in "\r\n\t ")
    trimmed = raw.rstrip()
    return max(0, chars * 3 // 4 - (len(trimmed) - len(trimmed.rstrip("="))))


__all__ = [
    "MAX_MBOX_MESSAGES",
    "MAX_MIME_CONTAINERS",
    "MailUploadInvalid",
    "parse_eml",
    "parse_mbox",
]
