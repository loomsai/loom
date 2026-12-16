"""`knowledge.grep` against a running server and its ClickHouse: every line of the
namespace's documents that matches a pattern, in path and line order, page after page;
nothing of a namespace the caller cannot read; a bad pattern refused before any read; a
write found by the next call; the op over MCP and on the assistant's toolset; `loom docs
grep` printing `uri:line:text`; and the same answers under the Postgres authority."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit_sync, unique_org

ROOT = Path(__file__).resolve().parents[2]
OP = "knowledge.grep"

# A frontmatter, headings (one with no body), carriage returns, an inline marker comment,
# and lines the pattern does not match.
DOCUMENTS = {
    "docs/a.md": (
        "---\ntitle: Token rotation\ntags: [auth]\n---\n"
        "# Token rotation\r\n"
        "Rotate the signing token every 90 days.\r\n"
        "## Empty\r\n"
        "## Steps\r\n"
        "Revoke the old token <!-- loom:anchor rotate --> after the new one serves.\r\n"
        "\r\n"
        "Done.\r\n"
    ),
    "docs/adr/0001.md": "# ADR 1\n\nWe keep TOKEN names upper case.\nno match here\n",
    "notes/token.md": "token\ntoken token\n# token heading",
    "notes/plain.md": "Nothing to see.\n",
}


@dataclass
class Tenant:
    base: str
    org: str
    ns: str
    token: str

    def post(self, op: str, body: dict[str, Any], *, token: str = "") -> httpx.Response:
        headers = {"Authorization": f"Bearer {token or self.token}"}
        payload = {"org": self.org, "namespace": self.ns, **body}
        return past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=payload, headers=headers, timeout=60)
        )

    def ok(self, op: str, body: dict[str, Any], **kw: str) -> dict[str, Any]:
        r = self.post(op, body, **kw)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer = dict(r.json())
        assert "ignored_args" not in answer, answer["ignored_args"]
        return answer

    def write(self, documents: dict[str, str]) -> None:
        for uri, content in documents.items():
            self.ok("knowledge.add", {"source_uri": uri, "title": uri, "content": content})

    def grep_all(self, body: dict[str, Any], *, pages: int = 50) -> list[dict[str, Any]]:
        """Every page of a grep, followed by its cursor; each page but the last is
        truncated."""
        found: list[dict[str, Any]] = []
        cursor = None
        for _ in range(pages):
            page = self.ok(OP, {**body, **({"cursor": cursor} if cursor else {})})
            found += page["lines"]
            cursor = page["next_cursor"]
            assert page["truncated"] is (cursor is not None), page
            if cursor is None:
                return found
        raise AssertionError(f"still truncated after {pages} pages")


@pytest.fixture
def tenant(control_plane_url: str, mint_test_token: Any) -> Tenant:
    org = unique_org("grep")
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="grep-writer")
    return Tenant(control_plane_url, org, f"kb-{uuid.uuid4().hex[:8]}", token)


def _lines(text: str) -> list[str]:
    """The lines of `text` as knowledge.get `lines` numbers them."""
    parts = text.split("\n") if text else []
    if parts and parts[-1] == "":
        parts.pop()
    return [p.removesuffix("\r") for p in parts]


def _brute_force(t: Tenant, uris: list[str], pattern: str, flags: int) -> list[tuple]:
    """(namespace, source_uri, line, text) of every line of each document's knowledge.get
    content that `pattern` matches, in path and line order."""
    expected = []
    for uri in sorted(uris):
        got = t.ok("knowledge.get", {"source_uri": uri})
        assert got["found"], got
        for n, text in enumerate(_lines(got["content"]), start=1):
            if re.search(pattern, text, flags):
                expected.append((t.ns, uri, n, text))
    return expected


def _rows(lines: list[dict[str, Any]]) -> list[tuple]:
    return [(x["namespace"], x["source_uri"], x["line"], x["text"]) for x in lines]


def test_a_regex_grep_returns_every_matching_line_with_path_and_line(tenant: Tenant) -> None:
    """Each matching line, its namespace, path and number, equals a brute force over each
    document's `knowledge.get` content, with and without `ignore_case`: frontmatter,
    heading and marker lines are lines like any other, and a carriage return belongs to
    the line break. Fails when a line is missed, numbered apart from `knowledge.get
    lines`, keeps its carriage return, or comes out of path order."""
    tenant.write(DOCUMENTS)
    pattern = r"^#|token|^tags:"
    for ignore_case, flags in ((False, 0), (True, re.IGNORECASE)):
        body = {"pattern": pattern, "mode": "regex", "ignore_case": ignore_case, "limit": 1000}
        page = tenant.ok(OP, body)
        assert (page["truncated"], page["next_cursor"]) == (False, None), page
        assert page["scanned_documents"] == len(DOCUMENTS)
        expected = _brute_force(tenant, list(DOCUMENTS), pattern, flags)
        assert expected and _rows(page["lines"]) == expected
        assert not any("\r" in x["text"] for x in page["lines"])

    part = tenant.ok(OP, {"pattern": "token", "uri_prefix": ["notes/"], "context": 1})
    assert [(x["source_uri"], x["line"]) for x in part["lines"]] == [
        ("notes/token.md", 1),
        ("notes/token.md", 2),
        ("notes/token.md", 3),
    ]
    # The lines around a match that the answer returns as matches are not repeated.
    assert [(x["context_before"], x["context_after"]) for x in part["lines"]] == [([], [])] * 3


def test_grep_omits_documents_the_caller_cannot_read(tenant: Tenant, mint_test_token: Any) -> None:
    """A reader of one namespace greps it for text that only another namespace of the org
    holds: no line, and `scanned_documents` counts the reader's own documents alone.
    Naming the other namespace, in `namespaces` or as `namespace`, is a 403 whose body
    holds none of its text. Fails when grep reads past the caller's namespaces or counts a
    document it may not read."""
    secret = f"secret-{uuid.uuid4().hex}"
    other = Tenant(tenant.base, tenant.org, f"kb-other-{uuid.uuid4().hex[:6]}", tenant.token)
    other.write({"vault/key.md": f"The key is {secret}.\n"})
    tenant.write({"vault/a.md": "Nothing secret.\n", "vault/b.md": "Still nothing.\n"})
    assert _rows(other.ok(OP, {"pattern": secret})["lines"]) == [
        (other.ns, "vault/key.md", 1, f"The key is {secret}.")
    ]

    reader = mint_test_token(
        org=tenant.org, namespaces=[tenant.ns], roles=["viewer"], subject="grep-reader"
    )
    own = tenant.ok(OP, {"pattern": secret}, token=reader)
    assert (own["lines"], own["scanned_documents"]) == ([], 2), own
    for r in (
        tenant.post(OP, {"pattern": secret, "namespaces": [other.ns]}, token=reader),
        other.post(OP, {"pattern": secret}, token=reader),
    ):
        assert r.status_code == 403, r.text[:400]
        assert secret not in r.text and "vault/key.md" not in r.text


def test_grep_pages_with_its_cursor_until_not_truncated(tenant: Tenant) -> None:
    """Five documents of three matching lines each, read four lines a page, come back
    once each and in the order of one call that reads them all; the cursor refuses a
    different pattern. Fails when a page boundary drops or repeats a line."""
    tenant.write(
        {
            f"runbooks/{n}.md": "".join(f"step {k} of {n}\nskip\n" for k in range(3))
            for n in range(5)
        }
    )
    whole = tenant.ok(OP, {"pattern": "step", "limit": 1000})
    assert len(whole["lines"]) == 15
    paged = tenant.grep_all({"pattern": "step", "limit": 4})
    assert _rows(paged) == _rows(whole["lines"])

    first = tenant.ok(OP, {"pattern": "step", "limit": 4})
    assert first["truncated"] and first["next_cursor"]
    r = tenant.post(OP, {"pattern": "skip", "limit": 4, "cursor": first["next_cursor"]})
    assert r.status_code == 422, r.text[:400]


def test_a_bad_pattern_is_422_bad_pattern(tenant: Tenant) -> None:
    """An RE2 that does not compile, or one RE2 cannot run (a backreference), is a 422
    `bad_pattern` naming why; the same text as a literal is searched as written. Fails
    when the server greps with a broken pattern or answers 500."""
    tenant.write({"code/re.md": "match (a+)\\1 here\n"})
    for pattern in ("(unclosed", r"(a+)\1"):
        r = tenant.post(OP, {"pattern": pattern, "mode": "regex"})
        assert r.status_code == 422, r.text[:400]
        assert r.json()["detail"]["reason"] == "bad_pattern", r.text[:400]
    literal = tenant.ok(OP, {"pattern": r"(a+)\1"})
    assert _rows(literal["lines"]) == [(tenant.ns, "code/re.md", 1, "match (a+)\\1 here")]


def test_grep_right_after_a_write_finds_it(tenant: Tenant) -> None:
    """A document written and then rewritten is found by the grep sent right after each
    write, with its text of that moment. Fails when grep reads a replica that has not
    seen the caller's own write, or serves an older revision's line."""
    word = f"w{uuid.uuid4().hex[:10]}"
    tenant.write({"fresh.md": f"first {word}\n"})
    assert _rows(tenant.ok(OP, {"pattern": word})["lines"]) == [
        (tenant.ns, "fresh.md", 1, f"first {word}")
    ]
    tenant.write({"fresh.md": f"intro\nsecond {word}\n"})
    assert _rows(tenant.ok(OP, {"pattern": word})["lines"]) == [
        (tenant.ns, "fresh.md", 2, f"second {word}")
    ]


def _mcp(t: Tenant, body: dict[str, Any], *, toolset: str = "") -> dict[str, Any]:
    r = httpx.post(
        f"{t.base}/mcp" + (f"?toolset={toolset}" if toolset else ""),
        json={"jsonrpc": "2.0", "id": 1, **body},
        headers={
            "Authorization": f"Bearer {t.token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        },
        timeout=60,
    )
    assert r.status_code == 200, r.text[:400]
    assert "error" not in r.json(), r.text[:400]
    return dict(r.json()["result"])


def test_grep_is_reached_through_loom_op_and_listed_on_the_assistant_toolset(
    tenant: Tenant,
) -> None:
    """`loom_op` runs `knowledge.grep` and answers its lines; the assistant's toolset lists
    `loom_knowledge_grep`. Fails when the op is left off either surface."""
    tenant.write({"mcp/a.md": "one\nthe mcp line\n"})
    arguments = {"org": tenant.org, "namespace": tenant.ns, "pattern": "mcp line"}
    result = _mcp(
        tenant,
        {
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": {"op": OP, "arguments": arguments}},
        },
    )
    assert result.get("isError") is not True, result
    assert _rows(result["structuredContent"]["lines"]) == [
        (tenant.ns, "mcp/a.md", 2, "the mcp line")
    ]
    tools = {
        t["name"]
        for t in _mcp(tenant, {"method": "tools/list", "params": {}}, toolset="assistant")["tools"]
    }
    assert "loom_knowledge_grep" in tools


def test_loom_docs_grep_prints_path_line_text(tenant: Tenant) -> None:
    """`loom docs grep` prints each matching line as `uri:line:text` and exits 0; a
    pattern no line holds prints nothing and exits 1. Fails when the command prints
    another shape or answers a missing match as a success."""
    tenant.write({"cli/a.md": "alpha\nthe cli line\n", "cli/b.md": "cli line again\n"})
    env = {
        **os.environ,
        "LOOM_API_KEY": tenant.token,
        "LOOM_BASE_URL": tenant.base,
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(ROOT / "sdk" / "python"), os.environ.get("PYTHONPATH")])
        ),
    }

    def grep(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "loom",
                "docs",
                "grep",
                "--org",
                tenant.org,
                "--namespace",
                tenant.ns,
                *args,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=ROOT,
        )

    found = grep("cli line", "cli/")
    assert (found.returncode, found.stdout) == (
        0,
        "cli/a.md:2:the cli line\ncli/b.md:1:cli line again\n",
    ), found.stderr
    missing = grep(f"absent-{uuid.uuid4().hex}")
    assert (missing.returncode, missing.stdout) == (1, ""), missing.stderr


def test_grep_under_the_postgres_authority(tenant: Tenant) -> None:
    """Under the Postgres authority a written document is found at once, and a deleted
    one is gone and not counted, whatever ClickHouse holds of it yet. Fails when grep
    serves a row its head no longer serves."""
    health = httpx.get(f"{tenant.base}/v1/health", timeout=10).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    word = f"pg{uuid.uuid4().hex[:10]}"
    tenant.write({"pg/kept.md": f"kept {word}\n", "pg/gone.md": f"gone {word}\n"})
    found = tenant.ok(OP, {"pattern": word})
    assert [x["source_uri"] for x in found["lines"]] == ["pg/gone.md", "pg/kept.md"]
    tenant.ok("knowledge.delete", {"source_uri": "pg/gone.md"})
    after = tenant.ok(OP, {"pattern": word})
    assert _rows(after["lines"]) == [(tenant.ns, "pg/kept.md", 1, f"kept {word}")]
    assert after["scanned_documents"] == 1
