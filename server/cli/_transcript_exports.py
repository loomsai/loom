"""Readers, filters, selection, and client-side redaction for Claude and
ChatGPT account data export `.zip` archives (`loom ingest-transcript`)."""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
)
# The redaction below is the Python spelling of the coding-agent plugins' `redactSecrets`
# patterns (`integrations/claude-code-plugin/lib/loom-client.mjs`), held to the same cases
# (`sdk/testdata/secret_vectors.json`).
_TOKEN_SHAPES_RE = re.compile(
    r"\b(?:(?:AKIA|ASIA)[0-9A-Z]{16}|(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{20,}"
    r"|github_pat_\w{20,}|(?:xox[abeoprs]-|xapp-|xoxe\.xox[bp]-)[A-Za-z0-9-]{10,}"
    r"|sk-(?:ant|proj)-[\w-]{20,}|glpat-[\w-]{20,})\b",
    re.ASCII,
)
# A database client's password on its command line (`mysql -p…`, `mongosh -p …`,
# `redis-cli -a …`) or in its environment (`PGPASSWORD=…`): the flag or name and a quote
# stay, the value goes, to its end.
_PASSWORD_ARGUMENT_RE = re.compile(
    r"((?:\b(?:mysql|mysqldump|mysqladmin|mariadb)\b[^\n]{0,256}?[ \t](?:-p|--pass(?:word)?=)"
    r"|\b(?:clickhouse-client|mongosh)\b[^\n]{0,256}?[ \t]--password(?:=|[ \t]{1,8})"
    r"|\bmongosh\b[^\n]{0,256}?[ \t]-p[ \t]{0,8}"
    r"|\bredis-cli\b[^\n]{0,256}?[ \t](?:-a|--pass)[ \t]{1,8}"
    r"|\b[A-Z][A-Z0-9_]{0,63}(?:PASSWORD|PASSWD|_PWD)=)[\"']?)(?![$<{%\[-])[^\s\"']{6,}",
    re.ASCII,
)
# A link's signature (`&sig=…`, `?X-…-Signature=…`) or the token that grants access by
# itself (`?token=…`, `&key=…`), a value with a digit and a letter, to its end: the
# parameter stays, the value goes.
_SIGNED_LINK_RE = re.compile(
    r"([?&](?:(?:[a-z0-9]{1,16}-){0,3}signature|sig)=)"
    r"(?=[A-Za-z0-9%/+=_.-]{0,511}?\d)(?=[A-Za-z0-9%/+=_.-]{0,511}?[A-Za-z])"
    r"[A-Za-z0-9%/+=_.-]{16,}",
    re.ASCII | re.I,
)
_CAPABILITY_URL_RE = re.compile(
    r"([?&](?:access_token|private_token|token|api_key|apikey|key|auth)=)"
    r"(?=[A-Za-z0-9%_.~-]{0,255}?\d)(?=[A-Za-z0-9%_.~-]{0,255}?[A-Za-z])"
    r"[A-Za-z0-9%_.~-]{20,}",
    re.ASCII | re.I,
)
# A webhook URL (a `hooks.` or `webhook(s).` host, or a `/hooks/` or `/webhook(s)/` path) up
# to a segment that is a token of 16 or more characters with a digit and a letter, to its
# end: the scheme and host stay, the path goes. A name that a `.`, `~` or `@` goes on from
# (`check-v2.sh`, a file in a `hooks/` directory) is not a token.
_WEBHOOK_TOKEN = r"(?![\w-]{0,128}[.~@])(?=[\w-]{0,127}\d)(?=[\w-]{0,127}[A-Za-z])[\w-]{16,}"
_WEBHOOK_URL_RE = re.compile(
    r"(https://(?:[A-Za-z0-9-]{1,63}\.){0,3}(?:hooks|webhooks?)\.[A-Za-z0-9.-]{1,200}/)"
    r"(?:[\w.~@-]{1,64}/){0,4}" + _WEBHOOK_TOKEN + r"|(https://[A-Za-z0-9.-]{1,253}/)"
    r"(?:[\w.~-]{1,64}/){0,4}(?:webhooks?|hooks)/(?:[\w.~@-]{1,64}/){0,4}" + _WEBHOOK_TOKEN,
    re.ASCII | re.I,
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"""(?a:\b)([\w.-]{0,64}?(?:password|passwd|secret|secret[_-]?key|token|api[_-]?key"""
    r"""|access[_-]?key|private[_-]?key)(?a:\b)["']?(?:[^\S\r\n]|\ufeff)*[=:](?:[^\S\r\n]|\ufeff)*"""
    # A quoted value may start on a later line, past blank lines and any line
    # break (CRLF, LF or a lone CR), as valid JSON allows.
    # One character class spans the blank lines, so a run of them has one way
    # to match and a failed quote check backtracks in linear time.
    r"""(?:[\r\n][\s\ufeff]*(?=["']))?)"""
    # An unfinished quoted value may end in a lone backslash.
    r"""("(?:\\[^\r\n]|[^"\\\r\n])*\\?(?:"|(?=\r|\n|$))"""
    r"""|'(?:\\[^\r\n]|[^'\\\r\n])*\\?(?:'|(?=\r|\n|$))"""
    r"""|(?:\\[^\r\n]|[^\s\ufeff"'\\,;}])+)""",
    re.IGNORECASE,
)
_JWT_RE = re.compile(r"\beyJ[\w-]{0,512}\.[\w-]{1,8192}\.[\w-]{0,1024}", re.ASCII)
_BEARER_RE = re.compile(r"(?a:\b)(Bearer)(?:[^\S\r\n]|\ufeff)+[^\s\ufeff\"'\\]+", re.IGNORECASE)
_BASIC_AUTH_RE = re.compile(
    r"((?a:\b)Authorization[\"']?(?:[^\S\r\n]|\ufeff)*[:=](?:[^\S\r\n]|\ufeff)*[\"']?Basic)"
    r"(?:[^\S\r\n]|\ufeff)+[^\s\ufeff\"'\\]+",
    re.I,
)
# `https://user:pass@host` or `redis://:pass@host`, its slashes escaped or not
# (`https:\/\/` in JSON text)
_URL_CREDENTIALS_RE = re.compile(
    r"(?a:\b)([a-z][a-z0-9+.-]{0,31}:(?:\\?/){2})[^\s\ufeff/@\"':]{0,256}:[^\s\ufeff/@\"']{0,256}@",
    re.I,
)


@dataclass(frozen=True)
class ExportTurn:
    """One normalized message turn from an exported conversation."""

    role: str
    content: str
    msg_id: str
    ts: datetime | None


@dataclass(frozen=True)
class ExportConversation:
    """One conversation parsed from a Claude or ChatGPT data export."""

    conv_id: str
    title: str
    created_at: datetime | None
    turns: list[ExportTurn]


def _quoted(value: str, replacement: str) -> str:
    q = value[0] if value and value[0] in ('"', "'") else ""
    return f"{q}{replacement}{q}"


def _has_closing_unescaped_quote(val: str, q: str) -> bool:
    if len(val) < 2 or val[-1] != q:
        return False
    backslashes = 0
    i = len(val) - 2
    while i >= 1 and val[i] == "\\":
        backslashes += 1
        i -= 1
    return backslashes % 2 == 0


def _multiline_quote_close(s: str, newline_pos: int, q: str) -> int | None:
    """If an unclosed quoted secret continues onto the immediately following non-blank
    line and closes cleanly with `q` before a delimiter/EOL, or ends inside an
    escape there, return the end index.

    Only that one line is taken: a value over three or more lines keeps its later
    lines, so an unclosed quote never swallows the rest of a turn. The continuation
    must be one token: a quote that follows whitespace after the line's indentation
    ends prose (`the dogs' bowls`, `then it printed "done"`), not the value."""
    i = newline_pos
    if i < len(s) and s[i] == "\r":
        i += 1
    if i >= len(s) or s[i] != "\n":
        return None
    line_start = i + 1
    line_end = s.find("\n", line_start)
    if line_end == -1:
        line_end = len(s)
    line = s[line_start:line_end].rstrip("\r")
    if not line.strip():
        return None
    idx = 0
    while idx < len(line):
        ch = line[idx]
        if ch == "\\":
            idx += 2
            continue
        if ch == q:
            if any(c.isspace() for c in line[:idx].lstrip()):
                return None
            after = line[idx + 1 : idx + 2]
            if after and after not in (" ", "\t", ",", ";", ".", ":", ">", "}", "]", ")"):
                return None
            return line_start + idx + 1
        idx += 1
    # No close: a one-token line that ends inside an escape (a lone backslash, or
    # an escaped quote) is the value cut there, so the whole line is the value.
    token = line.strip()
    cut = idx > len(line) or token.endswith("\\" + q)
    if token and cut and not any(c.isspace() for c in token):
        return line_start + len(line.rstrip())
    return None


def _redact_secret_assignments(s: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _SECRET_ASSIGNMENT_RE.finditer(s):
        if m.start() < pos:
            continue
        val = m.group(2)
        end = m.end()
        if val and val[0] in ('"', "'"):
            q = val[0]
            if not _has_closing_unescaped_quote(val, q) and end < len(s) and s[end] in ("\r", "\n"):
                cont_end = _multiline_quote_close(s, end, q)
                if cont_end is not None:
                    end = cont_end
        out.append(s[pos : m.start()])
        out.append(f"{m.group(1)}{_quoted(val, '[redacted]')}")
        pos = end
    out.append(s[pos:])
    return "".join(out)


def redact_secrets(text: str, token: str | None = None) -> str:
    """Redact what the JS plugins' `redactSecrets` does: private keys, common
    provider tokens, secret assignments, database client passwords, signed,
    capability and webhook links, JWTs, bearer/basic auth, URL credentials, and the
    caller's own token. Unlike the JS version, a quoted assignment honours
    backslash escapes and spans at most one continuation line, a single token."""
    s = str(text or "")
    if token and len(token) >= 8:
        s = s.replace(token, "[redacted]")
    s = _PRIVATE_KEY_RE.sub("[redacted private key]", s)
    s = _TOKEN_SHAPES_RE.sub("[redacted]", s)
    s = _redact_secret_assignments(s)
    # before the link rules, so a JWT in a link's query goes whole
    s = _JWT_RE.sub("[redacted]", s)
    s = _PASSWORD_ARGUMENT_RE.sub(r"\1[redacted]", s)
    s = _SIGNED_LINK_RE.sub(r"\1[redacted]", s)
    s = _CAPABILITY_URL_RE.sub(r"\1[redacted]", s)
    s = _WEBHOOK_URL_RE.sub(lambda m: f"{m[1] or m[2]}[redacted]", s)
    s = _BEARER_RE.sub(r"\1 [redacted]", s)
    s = _BASIC_AUTH_RE.sub(r"\1 [redacted]", s)
    return _URL_CREDENTIALS_RE.sub(r"\1[redacted]@", s)


def redact_head(text: str, max_chars: int | None = None, token: str | None = None) -> str:
    """Redact secrets before truncating to `max_chars` so a clipped secret
    cannot slip past its pattern."""
    if max_chars is None:
        from server.settings import settings

        max_chars = settings.transcript_export_max_content_chars
    return redact_secrets(text, token=token)[:max_chars]


def _parse_iso_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except (OverflowError, ValueError):
        return None
    return dt if dt.year >= 1900 else None


def _parse_epoch_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return None
    try:
        dt = datetime.fromtimestamp(float(raw), tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return dt if dt.year >= 1900 else None


def _fallback_msg_id(conv_id: str, idx: int, role: str, content: str) -> str:
    digest = hashlib.sha256(f"{conv_id}\n{idx}\n{role}\n{content}".encode()).hexdigest()
    return digest[:32]


_MIN_CH_TS = datetime(1900, 1, 1, tzinfo=UTC)
_MAX_EXPORT_JSON_BYTES = (
    512 * 1024 * 1024  # not a setting: fixed zip-bomb memory guard for client-side export parsing
)


def _floor_ms(dt: datetime) -> datetime:
    """Truncate a datetime to ClickHouse DateTime64(3) millisecond precision."""
    return dt.replace(microsecond=(dt.microsecond // 1000) * 1000)


def normalize_turn_timestamps(
    turns: list[ExportTurn], conv_ts: datetime | None
) -> list[ExportTurn]:
    """Fill missing turn timestamps deterministically at millisecond precision
    so ClickHouse `(ts, msg_id)` ordering never swaps branch order on ties."""
    if not turns:
        return turns
    first_known_ms = next((_floor_ms(t.ts) for t in turns if t.ts is not None), None)
    now_ms = _floor_ms(datetime.now(UTC))
    if first_known_ms is not None and first_known_ms > now_ms:
        first_known_ms = now_ms
    one_ms = timedelta(milliseconds=1)

    raw_ts: list[datetime | None] = []
    prev_ts: datetime | None = None
    for turn in turns:
        ts = _floor_ms(turn.ts) if turn.ts is not None else None
        if ts is not None and ts > now_ms:
            ts = now_ms
        if ts is None:
            if prev_ts is not None:
                ts = prev_ts + one_ms
            elif conv_ts is not None:
                conv_ms = min(_floor_ms(conv_ts), now_ms)
                ts = (
                    min(conv_ms, first_known_ms - one_ms) if first_known_ms is not None else conv_ms
                )
            elif first_known_ms is not None:
                ts = first_known_ms - one_ms
        elif prev_ts is not None and ts <= prev_ts:
            ts = prev_ts + one_ms
        if ts is not None:
            if ts < _MIN_CH_TS:
                ts = _MIN_CH_TS
            prev_ts = ts
        raw_ts.append(ts)

    if raw_ts[-1] is not None and raw_ts[-1] > now_ms:
        raw_ts[-1] = now_ms
        for i in range(len(raw_ts) - 2, -1, -1):
            cur, nxt = raw_ts[i], raw_ts[i + 1]
            if cur is not None and nxt is not None and cur >= nxt:
                raw_ts[i] = nxt - one_ms

    return [
        ExportTurn(role=turn.role, content=turn.content, msg_id=turn.msg_id, ts=ts)
        for turn, ts in zip(turns, raw_ts, strict=True)
    ]


def _claude_msg_text(msg: dict[str, Any]) -> str:
    blocks = msg.get("content")
    if isinstance(blocks, list):
        parts: list[str] = []
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t.strip())
        if parts:
            return "\n".join(parts).strip()
    text = msg.get("text")
    return text.strip() if isinstance(text, str) and text.strip() else ""


def _parse_claude_conversation(conv: dict[str, Any], index: int) -> ExportConversation | None:
    conv_id = str(conv.get("uuid") or "").strip()
    if not conv_id:
        conv_id = hashlib.sha256(f"claude-{index}-{conv.get('name', '')}".encode()).hexdigest()[:16]
    title = str(conv.get("name") or "").strip() or "(untitled)"
    conv_ts = _parse_iso_ts(conv.get("created_at"))
    turns: list[ExportTurn] = []
    raw_messages = conv.get("chat_messages")
    for i, msg in enumerate(raw_messages if isinstance(raw_messages, list) else []):
        if not isinstance(msg, dict):
            continue
        sender = str(msg.get("sender") or "").lower()
        role = "user" if sender == "human" else ("assistant" if sender == "assistant" else "")
        if not role:
            continue
        content = _claude_msg_text(msg)
        if not content:
            continue
        msg_id = str(msg.get("uuid") or "").strip() or _fallback_msg_id(conv_id, i, role, content)
        msg_ts = _parse_iso_ts(msg.get("created_at"))
        turns.append(ExportTurn(role=role, content=content, msg_id=msg_id, ts=msg_ts))
    if not turns:
        return None
    return ExportConversation(
        conv_id=conv_id,
        title=title,
        created_at=conv_ts,
        turns=normalize_turn_timestamps(turns, conv_ts),
    )


def _node_create_time(node: dict[str, Any]) -> float | None:
    msg = node.get("message")
    if not isinstance(msg, dict):
        return None
    parsed = _parse_epoch_ts(msg.get("create_time"))
    return parsed.timestamp() if parsed is not None else None


def _has_mapped_child(node: dict[str, Any], mapping: dict[str, Any]) -> bool:
    children = node.get("children")
    return isinstance(children, list) and any(isinstance(c, str) and c in mapping for c in children)


def _branch_score(
    nid: str,
    mapping: dict[str, Any],
    cache: dict[str, tuple[bool, float, bool, int]],
) -> tuple[bool, float, bool, int, str]:
    """Rank a candidate leaf by the latest timestamp and message presence in its ancestry."""
    path: list[str] = []
    seen: set[str] = set()
    cur: str | None = nid
    has_ts = False
    best_ts = 0.0
    has_msg = False
    depth = 0
    hit_cycle = False
    while cur is not None and cur in mapping:
        if cur in cache:
            has_ts, best_ts, has_msg, depth = cache[cur]
            break
        if cur in seen:
            hit_cycle = True
            break
        seen.add(cur)
        node = mapping[cur]
        if not isinstance(node, dict):
            break
        path.append(cur)
        parent = node.get("parent")
        cur = parent if isinstance(parent, str) else None
    for node_id in reversed(path):
        node = mapping[node_id]
        ts = _node_create_time(node)
        if ts is not None and (not has_ts or ts > best_ts):
            has_ts = True
            best_ts = ts
        if not has_msg:
            msg = node.get("message")
            if isinstance(msg, dict) and _chatgpt_msg_text(msg):
                has_msg = True
        depth += 1
        if not hit_cycle:
            cache[node_id] = (has_ts, best_ts, has_msg, depth)
    return (has_ts, best_ts, has_msg, depth, nid)


def _chatgpt_active_nodes(
    mapping: dict[str, Any], current_node: Any
) -> list[tuple[str, dict[str, Any]]]:
    target: str | None = (
        current_node if isinstance(current_node, str) and current_node in mapping else None
    )
    if target is None:
        # Pick the latest leaf node (or latest node with a message) so we still walk one branch.
        leaves = [
            nid
            for nid, n in mapping.items()
            if isinstance(n, dict) and not _has_mapped_child(n, mapping)
        ]
        candidates = leaves or [nid for nid, n in mapping.items() if isinstance(n, dict)]
        if candidates:
            score_cache: dict[str, tuple[bool, float, bool, int]] = {}
            target = max(candidates, key=lambda nid: _branch_score(nid, mapping, score_cache))
    if target is None:
        return []
    chain: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    cur: str | None = target
    while cur is not None and cur not in seen and cur in mapping:
        seen.add(cur)
        node = mapping[cur]
        if not isinstance(node, dict):
            break
        chain.append((cur, node))
        parent = node.get("parent")
        cur = parent if isinstance(parent, str) else None
    chain.reverse()
    return chain


def _chatgpt_msg_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if isinstance(parts, list):
        chunks: list[str] = []
        for p in parts:
            if isinstance(p, str) and p.strip():
                chunks.append(p.strip())
            elif isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip():
                chunks.append(p["text"].strip())
        if chunks:
            return "\n".join(chunks).strip()
    text = content.get("text")
    return text.strip() if isinstance(text, str) else ""


def _parse_chatgpt_conversation(conv: dict[str, Any], index: int) -> ExportConversation | None:
    conv_id = str(conv.get("conversation_id") or conv.get("id") or "").strip()
    if not conv_id:
        conv_id = hashlib.sha256(f"chatgpt-{index}-{conv.get('title', '')}".encode()).hexdigest()[
            :16
        ]
    title = str(conv.get("title") or "").strip() or "(untitled)"
    conv_ts = _parse_epoch_ts(conv.get("create_time"))
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict):
        return None
    turns: list[ExportTurn] = []
    for i, (nid, node) in enumerate(_chatgpt_active_nodes(mapping, conv.get("current_node"))):
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        meta = msg.get("metadata")
        if isinstance(meta, dict) and meta.get("is_visually_hidden_from_conversation"):
            continue
        author = msg.get("author")
        role = str(author.get("role") or "").lower() if isinstance(author, dict) else ""
        if role not in ("user", "assistant"):
            continue
        content = _chatgpt_msg_text(msg)
        if not content:
            continue
        msg_id = str(msg.get("id") or nid or "").strip() or _fallback_msg_id(
            conv_id, i, role, content
        )
        msg_ts = _parse_epoch_ts(msg.get("create_time"))
        turns.append(ExportTurn(role=role, content=content, msg_id=msg_id, ts=msg_ts))
    if not turns:
        return None
    return ExportConversation(
        conv_id=conv_id,
        title=title,
        created_at=conv_ts,
        turns=normalize_turn_timestamps(turns, conv_ts),
    )


def _find_conversations_json(zf: zipfile.ZipFile) -> str | None:
    names = zf.namelist()
    if "conversations.json" in names:
        return "conversations.json"
    nested = sorted(n for n in names if n.endswith("/conversations.json"))
    return nested[0] if nested else None


def detect_export_format(records: list[Any]) -> str:
    """Return `'claude'` or `'chatgpt'` from parsed `conversations.json` records."""
    for item in records:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("chat_messages"), list) and "uuid" in item:
            return "claude"
        if isinstance(item.get("mapping"), dict):
            return "chatgpt"
    raise ValueError("unrecognized export format: expected Claude or ChatGPT conversations.json")


def _read_zip_member_bounded(zf: zipfile.ZipFile, member: str, max_bytes: int) -> bytes:
    buf = bytearray()
    with zf.open(member, "r") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            if len(buf) + len(chunk) > max_bytes:
                raise ValueError(
                    f"export {member} exceeds maximum supported size of {max_bytes} bytes"
                )
            buf.extend(chunk)
    return bytes(buf)


def read_export_zip(path: Path) -> tuple[str, list[ExportConversation]]:
    """Read a Claude or ChatGPT `.zip` export without modifying the archive."""
    try:
        zf_ctx = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as e:
        raise ValueError(f"invalid zip archive {path}: {e}") from e
    with zf_ctx as zf:
        member = _find_conversations_json(zf)
        if not member:
            raise ValueError(f"no conversations.json found in {path}")
        try:
            raw_bytes = _read_zip_member_bounded(zf, member, _MAX_EXPORT_JSON_BYTES)
        except (
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            zlib.error,
            EOFError,
            RuntimeError,
            NotImplementedError,
        ) as e:
            raise ValueError(f"invalid zip archive {path}: {e}") from e
        try:
            records = json.loads(raw_bytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ValueError(f"invalid JSON in {member}: {e}") from e
    if not isinstance(records, list):
        raise ValueError(f"expected a JSON array in {member}")
    if not records:
        return "claude", []
    fmt = detect_export_format(records)
    parser = _parse_claude_conversation if fmt == "claude" else _parse_chatgpt_conversation
    convs: list[ExportConversation] = []
    for idx, item in enumerate(records):
        if isinstance(item, dict):
            parsed = parser(item, idx)
            if parsed is not None:
                convs.append(parsed)
    convs.sort(
        key=lambda c: c.created_at or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    return fmt, convs


def parse_date_bound(raw: str, *, end_of_day: bool = False) -> datetime:
    """Parse a `YYYY-MM-DD` or ISO-8601 date string into a UTC datetime."""
    s = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        dt = datetime.fromisoformat(s).replace(tzinfo=UTC)
        return dt.replace(hour=23, minute=59, second=59, microsecond=999999) if end_of_day else dt
    parsed = _parse_iso_ts(s)
    if parsed is None:
        raise ValueError(f"invalid date {raw!r}; expected YYYY-MM-DD or ISO-8601")
    return parsed


def filter_conversations(
    convs: list[ExportConversation],
    *,
    title: str = "",
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[ExportConversation]:
    """Filter conversations by title substring and/or UTC date range."""
    needle = title.strip().lower()
    out: list[ExportConversation] = []
    for c in convs:
        if needle and needle not in c.title.lower():
            continue
        if (since or until) and c.created_at is None:
            continue
        if since and c.created_at is not None and c.created_at < since:
            continue
        if until and c.created_at is not None and c.created_at > until:
            continue
        out.append(c)
    return out


def parse_selection(spec: str, convs: list[ExportConversation]) -> list[ExportConversation]:
    """Parse `'all'`, 1-based indices/ranges (`'1,3-5'`), or conversation IDs."""
    text = spec.strip()
    if not text or text.lower() == "q":
        return []
    if text.lower() == "all":
        return list(convs)
    by_id = {c.conv_id: c for c in convs}
    picked: list[ExportConversation] = []
    seen_ids: set[str] = set()
    for part in (p.strip() for p in text.split(",") if p.strip()):
        if part in by_id:
            if part not in seen_ids:
                seen_ids.add(part)
                picked.append(by_id[part])
            continue
        m = re.fullmatch(r"(\d+)-(\d+)", part)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo < 1 or hi > len(convs) or lo > hi:
                raise ValueError(f"selection range {part!r} out of bounds (1..{len(convs)})")
            for idx in range(lo, hi + 1):
                c = convs[idx - 1]
                if c.conv_id not in seen_ids:
                    seen_ids.add(c.conv_id)
                    picked.append(c)
            continue
        if part.isdigit():
            idx = int(part)
            if idx < 1 or idx > len(convs):
                raise ValueError(f"selection index {idx} out of bounds (1..{len(convs)})")
            c = convs[idx - 1]
            if c.conv_id not in seen_ids:
                seen_ids.add(c.conv_id)
                picked.append(c)
            continue
        raise ValueError(f"invalid selection token {part!r}")
    return picked


_CONTROL_ESCAPE = {"\n": r"\n", "\r": r"\r", "\t": r"\t", "\u2028": r"\u2028", "\u2029": r"\u2029"}
# A bidi control reorders the text after it on a terminal, so a title or a path could read
# as another.
_BIDI_CONTROLS = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)


def sanitize_display_title(title: str) -> str:
    """Keep `title` on a single line and escape terminal control and bidi characters."""
    out: list[str] = []
    for ch in title:
        if ch in _CONTROL_ESCAPE:
            out.append(_CONTROL_ESCAPE[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F or 0x80 <= ord(ch) <= 0x9F:
            out.append(f"\\x{ord(ch):02x}")
        elif ch in _BIDI_CONTROLS:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


def format_conversation_table(fmt: str, convs: list[ExportConversation]) -> str:
    """Render a compact numbered table of conversations (title, date, message count)."""
    lines = [f"Detected {fmt} export: {len(convs)} conversation(s)"]
    for i, c in enumerate(convs, 1):
        date_str = c.created_at.strftime("%Y-%m-%d") if c.created_at else "unknown   "
        lines.append(
            f"  {i:3d}. {date_str}  {len(c.turns):4d} msg(s)  {sanitize_display_title(c.title)}"
        )
    return "\n".join(lines)
