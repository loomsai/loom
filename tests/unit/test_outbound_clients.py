"""Every server sender checks the outbound host allowlist: an AST walk of server/ (the
commands under server/cli/ run on an operator's machine, not in a server process).

- An httpx client is built only by `server/clients/_http.py` and `server/core/hosts.py`,
  whose clients run `hosts.egress_hook` first. Nothing calls httpx's module-level helpers
  (`httpx.get`, `httpx.stream` and the rest), which send through a client of their own.
- A pinned send (the `sni_hostname` extension), which the hook does not check again, is
  made only where the same function vetted its host (`pinned_target` or `vet_host`).
- A module that opens a boto3 client guards it (`guard_boto_client`); the model provider
  that takes only credentials from boto3 sends through the model client.
- The two senders of other libraries, which
  `tests/unit/test_server_senders_follow_no_redirect.py` pins, check before they send.
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_FACTORIES = {"server/clients/_http.py", "server/core/hosts.py"}
_CLIENTS = {"AsyncClient", "Client"}
# httpx's module-level senders, each through a client without the hook.
_HELPERS = {"get", "post", "put", "patch", "delete", "head", "options", "stream", "request"}
_SENDERS = _CLIENTS | _HELPERS
_PINNED = {"server/auth/issuer_keys.py", "server/memory/app/classify.py", "server/core/webhooks.py"}
_VETTERS = {"pinned_target", "vet_host"}
_BOTO_GUARDED = {"server/core/object_store.py", "server/insights/app/analytics_export.py"}
_BOTO_CREDENTIALS_ONLY = {"server/clients/bedrock.py"}
_OTHER_SENDERS = {
    "server/llm/vertex_auth.py": ("_BoundedRequest", "__call__"),
    "server/embedding/local_models.py": ("_EgressChecked", "https_request"),
}


@functools.cache
def _modules() -> tuple[tuple[str, ast.Module], ...]:
    out = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        if not name.startswith("server/cli/"):
            out.append((name, ast.parse(path.read_text(encoding="utf-8"))))
    return tuple(out)


def _httpx_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """(names bound to the httpx module, names bound to one of its client classes or
    module-level helpers)."""
    modules, senders = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "httpx":
                    modules.add(alias.asname or "httpx")
        elif isinstance(node, ast.ImportFrom) and node.module == "httpx":
            for alias in node.names:
                if alias.name in _SENDERS:
                    senders.add(alias.asname or alias.name)
    return modules, senders


def _is_client(node: ast.expr, modules: set[str], senders: set[str]) -> bool:
    if isinstance(node, ast.Attribute):
        return (
            node.attr in _SENDERS and isinstance(node.value, ast.Name) and node.value.id in modules
        )
    return isinstance(node, ast.Name) and node.id in senders


def _client_sites(tree: ast.Module) -> list[int]:
    modules, senders = _httpx_names(tree)
    sites = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_client(node.func, modules, senders):
            sites.append(node.lineno)
        elif isinstance(node, ast.ClassDef) and any(
            _is_client(b, modules, senders) for b in node.bases
        ):
            sites.append(node.lineno)
    return sorted(sites)


def _called(node: ast.AST) -> set[str]:
    """The last name of every call under `node`."""
    out = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            f = sub.func
            if isinstance(f, ast.Attribute):
                out.add(f.attr)
            elif isinstance(f, ast.Name):
                out.add(f.id)
    return out


def _functions(tree: ast.Module) -> Iterator[tuple[str | None, ast.AST]]:
    """(class name or None, function) for every function, methods with their class."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield None, node
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef | ast.AsyncFunctionDef):
                    yield node.name, sub


def _sets_sni(node: ast.AST) -> bool:
    """Whether `node` sets the `sni_hostname` extension: a dict key, an item assignment or
    a keyword of that name."""

    def named(e: ast.AST | None) -> bool:
        return isinstance(e, ast.Constant) and e.value == "sni_hostname"

    for sub in ast.walk(node):
        if isinstance(sub, ast.Dict) and any(named(k) for k in sub.keys):
            return True
        if isinstance(sub, ast.Assign) and any(
            isinstance(t, ast.Subscript) and named(t.slice) for t in sub.targets
        ):
            return True
        if isinstance(sub, ast.keyword) and sub.arg == "sni_hostname":
            return True
    return False


def test_only_the_two_factories_build_an_httpx_client() -> None:
    found = {
        name: sites
        for name, tree in _modules()
        if name not in _FACTORIES and (sites := _client_sites(tree))
    }
    assert found == {}, (
        "send through a client built by server.clients._http.new_client (or server.core."
        "hosts.egress_client in server/core), never httpx.get and the like, so the egress "
        "check runs first"
    )


def test_a_pinned_send_is_made_only_where_its_host_was_vetted() -> None:
    pinning: dict[str, list[str]] = {}
    for name, tree in _modules():
        for cls, fn in _functions(tree):
            if _sets_sni(fn):
                where = f"{cls}.{fn.name}" if cls else fn.name  # type: ignore[attr-defined]
                assert _called(fn) & _VETTERS, f"{name}::{where} pins an unvetted host"
                pinning.setdefault(name, []).append(where)
        if _sets_sni(tree) and name not in pinning:
            pinning[name] = ["<module>"]
    assert set(pinning) == _PINNED, pinning


def _boto_opens(tree: ast.Module) -> list[ast.Call]:
    """Each `<session or boto3>.client("<service>", ...)` call."""
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "client"
        and n.args
        and isinstance(n.args[0], ast.Constant)
        and isinstance(n.args[0].value, str)
    ]


def _guarded(tree: ast.Module) -> set[ast.AST]:
    """The calls passed straight to `guard_boto_client`."""
    return {
        n.args[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute | ast.Name)
        and (n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id) == "guard_boto_client"
        and n.args
    }


def test_every_boto3_client_is_guarded() -> None:
    opening: set[str] = set()
    for name, tree in _modules():
        if not any(
            isinstance(n, ast.Import | ast.ImportFrom)
            and any(a.name.startswith("boto3") for a in n.names)
            or isinstance(n, ast.ImportFrom)
            and (n.module or "").startswith("boto3")
            for n in ast.walk(tree)
        ):
            continue
        opens = _boto_opens(tree)
        if not opens:
            continue
        opening.add(name)
        if name in _BOTO_CREDENTIALS_ONLY:
            continue
        guarded = _guarded(tree)
        unguarded = [n.lineno for n in opens if n not in guarded]
        assert not unguarded, f"{name}:{unguarded} opens a boto3 client without guard_boto_client"
    assert opening == _BOTO_GUARDED | _BOTO_CREDENTIALS_ONLY


def test_the_senders_of_other_libraries_check_before_they_send() -> None:
    trees = dict(_modules())
    for name, (cls, fn_name) in _OTHER_SENDERS.items():
        fns = [fn for c, fn in _functions(trees[name]) if c == cls and fn.name == fn_name]  # type: ignore[attr-defined]
        assert fns, f"{name} has no {fn_name}"
        assert "egress_check" in _called(fns[0]), f"{name}::{fn_name} sends unchecked"


def test_the_scan_finds_a_planted_client_and_an_unvetted_pin() -> None:
    planted = ast.parse(
        "import httpx as h\nfrom httpx import Client, post as send\nc = h.AsyncClient()\n"
        "class S(Client): pass\nh.get('u')\nwith h.stream('GET', 'u'): pass\nsend('u')\n"
        "h.Response(200)\n"
    )
    assert _client_sites(planted) == [3, 4, 5, 6, 7]
    fn = ast.parse("async def send(c):\n    await c.get('u', extensions={'sni_hostname': 'x'})\n")
    (_, node), *_ = _functions(fn)
    assert _sets_sni(node) and not _called(node) & _VETTERS
