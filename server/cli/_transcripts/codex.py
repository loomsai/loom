"""Codex rollout transcripts: `$CODEX_HOME/sessions/**/*.jsonl`, read only."""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

from server.cli._transcripts.model import (
    ScanContext,
    SessionInfo,
    SessionTurn,
    TranscriptClient,
    _read_jsonl_records,
    _strip_injected_tags,
    guarded,
    switch_text,
    ts_bounds,
)

# The repository's AGENTS.md, which Codex sends as a user message of its own.
_AGENTS_MD_PREFIX = "# AGENTS.md instructions for"


def _text_blocks(content: Any) -> list[str]:
    """A message's text blocks, a string as one."""
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [
            item["text"]
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ]
    return []


def _extract_codex_text(content: Any) -> str:
    return "\n".join(_text_blocks(content)).strip()


def parse_codex_jsonl(path: Path) -> tuple[SessionInfo, list[SessionTurn]] | None:
    """Parse a Codex rollout ``.jsonl`` file without modifying it."""
    turns: list[SessionTurn] = []
    session_id = ""
    project = ""
    meta_times: list[str] = []
    for rec in _read_jsonl_records(path):
        ts = str(rec.get("timestamp") or "").strip()
        payload = rec.get("payload")
        if not isinstance(payload, dict):
            continue
        if rec.get("type") == "session_meta":
            if not session_id and isinstance(payload.get("id"), str):
                session_id = payload["id"].strip()
            if not project and isinstance(payload.get("cwd"), str):
                project = payload["cwd"].strip()
            meta_times.append(str(payload.get("timestamp") or ts).strip())
            continue
        if rec.get("type") == "response_item" and payload.get("type") == "message":
            role = str(payload.get("role") or "").strip().lower()
            if role not in {"user", "assistant"}:
                continue
            content = payload.get("content")
            text = _extract_codex_text(content)
            switch: str | None = None
            if role == "user":
                text = _strip_injected_tags(text)
                if text.startswith(_AGENTS_MD_PREFIX):
                    continue
                switch = switch_text(_text_blocks(content))
            if text:
                turns.append(
                    SessionTurn(
                        role=role,
                        content=text,
                        timestamp=ts,
                        switch_text=None if switch == text else switch,
                    )
                )
    if not turns:
        return None
    first_ts, last_ts = ts_bounds(turns, *meta_times)
    info = SessionInfo(
        client=CLIENT_ID,
        session_id=session_id or path.stem,
        project=project,
        path=path,
        size_bytes=path.stat().st_size,
        first_ts=first_ts,
        last_ts=last_ts,
    )
    return info, turns


def _root(ctx: ScanContext) -> Path:
    base = ctx.env.get("CODEX_HOME", "").strip()
    return (Path(base).expanduser() if base else ctx.home / ".codex") / "sessions"


def scan(ctx: ScanContext) -> Iterator[SessionInfo]:
    root = _root(ctx)
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*.jsonl")):
        parsed = guarded(ctx, path, LABEL, partial(parse_codex_jsonl, path))
        if parsed is not None:
            yield parsed[0]


def turns(info: SessionInfo, ctx: ScanContext) -> list[SessionTurn]:
    parsed = parse_codex_jsonl(info.path)
    return parsed[1] if parsed else []


CLIENT_ID = "codex"
LABEL = "Codex"
CLIENT = TranscriptClient(id=CLIENT_ID, label=LABEL, plugin=True, scan=scan, turns=turns)
