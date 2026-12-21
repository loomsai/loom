"""One 200,000-character document read by character ranges against a running server, on
every surface that reads it: `loom docs cat --chars 0: --reply-chars N --json`, the Python
SDK's `knowledge.get_pages(chars=(0, None), reply_chars=N)` and the MCP fetch tool, each
following the answers' `cut.next` to the end. Given the same `reply_chars` the three serve
the same ranges, each joins to the stored text byte for byte, and each last page says the
read is complete; with no `reply_chars` an MCP read pages under the transport's ceiling."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.settings import settings
from tests.integration._resources import past_rate_limit_sync, unique_org

ROOT = Path(__file__).resolve().parents[2]
TOOLSET = "readonly"  # a listing that names the fetch tool
FETCH_TOOL = "loom_fetch"
REPLY_CHARS = 20_000
# Line breaks of both kinds and text outside ASCII, which the measure escapes.
TEXT = "".join(
    f"Entry {n}: the café ledger notes shift {n} at the north gate.\r\n" for n in range(1, 4_000)
)[:200_000]
MAX_PAGES = 60


@dataclass
class Tenant:
    base: str
    org: str
    ns: str
    token: str
    uri: str

    def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.token}"}
        payload = {"org": self.org, "namespace": self.ns, **body}
        r = past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=payload, headers=headers, timeout=120)
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def call(self, tool: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """The text block and the structured answer of `tool` on the listing."""
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        r = past_rate_limit_sync(
            lambda: httpx.post(
                f"{self.base}/mcp?toolset={TOOLSET}", json=body, headers=headers, timeout=120
            )
        )
        assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
        result = r.json()["result"]
        assert result.get("isError") is not True, result
        (block,) = result["content"]
        return str(block["text"]), dict(result["structuredContent"])


@pytest.fixture(scope="module")
def tenant(control_plane_url: str) -> Tenant:
    from server.auth.jwt import mint_token

    org, ns = unique_org("fetchranges"), f"kb-{uuid.uuid4().hex[:8]}"
    token = mint_token(
        subject="fetch-ranges", org=org, namespaces=[ns], roles=["writer"], ttl_seconds=1800
    )
    space = Tenant(control_plane_url, org, ns, token, "docs/ledger.md")
    space.post("knowledge.add", {"source_uri": space.uri, "title": "Ledger", "content": TEXT})
    return space


def _stored(t: Tenant) -> str:
    whole = t.post("knowledge.get", {"source_uri": t.uri})
    assert whole["complete"] is True and whole["body_total"] == len(whole["content"])
    return str(whole["content"])


def _ranges(pages: list[dict[str, Any]]) -> list[tuple[int, int]]:
    return [(p["range"]["char_start"], p["range"]["char_end"]) for p in pages]


def _cli_pages(t: Tenant) -> list[dict[str, Any]]:
    env = {
        **os.environ,
        "LOOM_API_KEY": t.token,
        "LOOM_BASE_URL": t.base,
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(ROOT / "sdk" / "python"), os.environ.get("PYTHONPATH")])
        ),
    }
    argv = [sys.executable, "-m", "loom", "docs", "cat", t.uri, "--chars", "0:"]
    argv += ["--reply-chars", str(REPLY_CHARS), "--json", "--org", t.org, "--namespace", t.ns]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=300, cwd=ROOT)
    assert done.returncode == 0, done.stderr[-2000:]
    return list(json.loads(done.stdout))


async def _sdk_pages(t: Tenant) -> list[dict[str, Any]]:
    from loom import Agent

    async with Agent(
        org=t.org, namespace=t.ns, agent="reader", api_key=t.token, base_url=t.base
    ) as agent:
        return [
            page
            async for page in agent.knowledge.get_pages(
                t.uri, chars=(0, None), reply_chars=REPLY_CHARS
            )
        ]


def _mcp_pages(t: Tenant, arguments: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Each answer of the fetch tool, then of each `cut.next` as rendered, called as
    given; every one names the fetch tool."""
    pages = [t.call(FETCH_TOOL, arguments)]
    while (call := (pages[-1][1].get("cut") or {}).get("next")) is not None:
        assert call["tool"] == FETCH_TOOL and len(pages) < MAX_PAGES, call
        pages.append(t.call(call["tool"], call["arguments"]))
    return pages


async def test_the_cli_the_sdk_and_mcp_serve_the_same_ranges(tenant: Tenant) -> None:
    """Fails when one surface pages at other ranges than the others at the same
    `reply_chars`, when a surface's pages do not join to the stored text, or when its
    last page does not say the read is complete."""
    stored = _stored(tenant)
    arguments = {
        "source_uri": tenant.uri,
        "namespace": tenant.ns,
        "chars": {"start": 0, "end": None},
        "reply_chars": REPLY_CHARS,
    }
    mcp = [answer for _, answer in _mcp_pages(tenant, arguments)]
    sdk = await _sdk_pages(tenant)
    cli = _cli_pages(tenant)
    assert len(sdk) > 10
    assert _ranges(cli) == _ranges(sdk) == _ranges(mcp)
    for pages in (cli, sdk, mcp):
        assert "".join(p["content"] for p in pages) == stored
        assert pages[-1]["complete"] is True
        assert not any(p.get("complete") for p in pages[:-1])


async def test_an_mcp_read_with_no_reply_chars_pages_under_the_ceiling(tenant: Tenant) -> None:
    """Fails when an MCP page outgrows the transport's ceiling, when its text block does
    not parse as JSON, or when the pages do not join to the stored text."""
    stored = _stored(tenant)
    ceiling = settings.mcp_reply_max_chars
    assert len(stored) > ceiling
    pages = _mcp_pages(tenant, {"source_uri": tenant.uri, "namespace": tenant.ns})
    assert len(pages) > 1
    for text, answer in pages:
        assert len(text) <= ceiling and json.loads(text)["content"] == answer["content"]
    assert all(a["cut"]["reason"] == "transport_ceiling" for _, a in pages[:-1])
    assert "".join(a["content"] for _, a in pages) == stored
    assert pages[-1][1]["complete"] is True
