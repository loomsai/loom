"""An error text names an org, a namespace, a branch, a repository, a collection or a
subject through `quoted_name`, `quoted_scope` or `shown_name`, unless a file's baseline
says so: a name a request sent is written whole between quotes with its escapes, or as
`(name not shown)`, and a text that formats it bare or with `repr` has no bound and can
hold a character a reader cannot see. The baseline only shrinks.

An error text is an f-string that stands inside the expression of a `raise`; inside an
argument of a call whose name ends in `Error`, `Exception` or `Refused`, or is
`scope_refusal`, `unwielded_note` or a route helper that builds a refusal (`_BUILDERS`);
inside `super().__init__(...)` of a class whose name ends in `Error`; as the value of a
local the same function later names inside one of those; or anywhere in a function named
`refusal` or `refusal_text` or ending in `_refusal`, `_message` or `_error`. A logging
call's arguments are not read, nor is `server/cli`, which prints to the operator who ran
it.

A counted value is a formatted value whose expression ends in a name that is, or holds
as a word between underscores, one of `_WORDS`. The expression is read through
attributes, subscripts, the operands of `or` and of a conditional expression, the calls
`sorted`, `list`, `tuple` and `str`, a `join` and the element of a comprehension. Bare
and `!r` count alike. A constant, a name in capitals, is not counted.

The scan does not see a name under another word (`{owner}`, `{parent}`, `{refused}`), a
name inside a call other than the ones it reads through (`{repr(org)}`,
`{namespace.strip()}`: the scan tells no quoting call from another call), a name inside
an operator expression (`{org + namespace}`), a name reached through a dict, a text built
in another function and passed in, a `%` or `.format` text, or a local that reaches the
error through a second local. Review those by hand. CH-free."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

from scripts.gates import ratchet
from tests.unit.test_exception_text_ratchet import _is_logging

ROOT = Path(__file__).resolve().parents[2]

_WORDS = frozenset(
    {
        "org",
        "orgs",
        "namespace",
        "namespaces",
        "ns",
        "branch",
        "branches",
        "repo",
        "repos",
        "repository",
        "collection",
        "collections",
        "subject",
        "caller",
        "principal",
    }
)
# The calls a formatted value is read through; a name inside any other call is not read.
_THROUGH = frozenset({"sorted", "list", "tuple", "str", "join"})
# The functions that build a refusal from the text they are passed.
_BUILDERS = frozenset(
    {"scope_refusal", "unwielded_note", "_refuse", "_refused", "_invalid", "_err", "_role_refused"}
)
_BUILDER_ENDS = ("Error", "Exception", "Refused")
_TEXT_FUNCTIONS = frozenset({"refusal", "refusal_text"})
_TEXT_FUNCTION_ENDS = ("_refusal", "_message", "_error")
_ASSIGNMENTS = (ast.Assign, ast.AnnAssign, ast.AugAssign)

# {path: org, namespace, branch, repository, collection and subject names an error text
# formats outside `quoted_name`, `quoted_scope` and `shown_name`}.
BASELINE = {
    "server/assistant/app/runtime.py": 3,
    "server/auth/agents.py": 8,
    "server/auth/jwt.py": 1,
    "server/auth/self_signup.py": 2,
    "server/clients/forgejo.py": 1,
    "server/code/app/admin.py": 4,
    "server/code/app/bisect.py": 1,
    "server/code/app/branch_diff.py": 1,
    "server/code/app/coverage_watch.py": 2,
    "server/code/app/cross_repo.py": 1,
    "server/code/app/diagram/change.py": 1,
    "server/code/app/diagram/handler.py": 1,
    "server/code/app/draft_doc.py": 2,
    "server/code/app/index/erasing.py": 2,
    "server/code/app/index/repo_registry.py": 8,
    "server/code/app/ingest.py": 8,
    "server/code/app/memory_links.py": 2,
    "server/code/app/read_bundle.py": 1,
    "server/code/app/repo_admin.py": 38,
    "server/code/app/repo_groups.py": 1,
    "server/code/domain/index/repos.py": 2,
    "server/core/cell_sync.py": 1,
    "server/core/org_admins.py": 2,
    "server/embedding/local_models.py": 1,
    "server/erasure/app/backends.py": 2,
    "server/erasure/domain/scopes.py": 1,
    "server/identity/app/account_admin.py": 12,
    "server/identity/app/agent_shares.py": 6,
    "server/identity/app/claim_release.py": 2,
    # A repository's 10-hex id (`repo:<id>`) the server made, which the scan reads as a name.
    "server/identity/app/code_refs.py": 1,
    "server/identity/app/collections.py": 7,
    "server/identity/app/grants.py": 11,
    "server/identity/app/invites.py": 4,
    "server/identity/app/me_service_accounts.py": 1,
    "server/identity/app/namespace.py": 3,
    "server/identity/app/namespace_membership.py": 6,
    "server/identity/app/namespace_rollback.py": 4,
    "server/identity/app/org_admin_changes.py": 4,
    "server/identity/app/skill_fork.py": 1,
    "server/insights/app/admin_routes.py": 1,
    "server/insights/app/sql_access.py": 2,
    "server/knowledge/app/assigned_sources.py": 4,
    "server/knowledge/app/conversations.py": 1,
    "server/knowledge/app/legal_holds.py": 3,
    "server/knowledge/app/protection.py": 2,
    "server/knowledge/app/schema_checks.py": 3,
    "server/knowledge/app/source_set_rules.py": 1,
    "server/knowledge/app/source_sync_recording.py": 2,
    "server/knowledge/app/sources.py": 9,
    "server/knowledge/app/writes.py": 2,
    "server/knowledge/store/pg_source_lock.py": 1,
    "server/knowledge/store/pg_suites.py": 1,
    "server/memory/app/blacklist.py": 3,
    "server/memory/app/bulk_set.py": 1,
    "server/memory/app/copy_ops.py": 4,
    "server/memory/app/decision.py": 2,
    "server/memory/app/exposure.py": 1,
    "server/memory/app/extraction_policy.py": 1,
    "server/memory/app/instructions_plan.py": 1,
    "server/memory/app/ops.py": 2,
    "server/memory/app/pg_admission.py": 1,
    "server/memory/app/procedure_evolve.py": 1,
    "server/memory/app/promote.py": 1,
    "server/memory/app/records.py": 1,
    "server/memory/app/reminders.py": 1,
    "server/memory/app/run_feedback.py": 1,
    "server/memory/app/stewardship.py": 6,
    "server/memory/app/update.py": 1,
    "server/memory/app/write.py": 2,
    "server/memory/store/decision_sources.py": 1,
    "server/router/directory.py": 3,
    "server/storage/retention_admission.py": 1,
    "server/tasks/app/run.py": 6,
    "server/tracker/app/patch_history.py": 2,
    "server/tracker/app/sources.py": 5,
    "server/tracker/store/source/base.py": 7,
    "server/tracker/store/source/builds.py": 2,
    "server/tracker/store/source/checks.py": 3,
    "server/transport/namespace_resolve.py": 1,
}


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _is_word(identifier: str) -> bool:
    """Whether `identifier` names a scope: a constant, in capitals, names none."""
    return not identifier.isupper() and any(part in _WORDS for part in identifier.split("_"))


def _names_a_scope(node: ast.AST) -> bool:
    """Whether a formatted expression ends in a counted name. A call outside `_THROUGH`,
    a quoting call or any other, and an operator expression are not read."""
    if isinstance(node, ast.BoolOp):
        return any(_names_a_scope(value) for value in node.values)
    if isinstance(node, ast.IfExp):
        return _names_a_scope(node.body) or _names_a_scope(node.orelse)
    if isinstance(node, ast.Subscript):
        return _names_a_scope(node.value)
    if isinstance(node, ast.GeneratorExp | ast.ListComp | ast.SetComp):
        return _names_a_scope(node.elt)
    if isinstance(node, ast.Call):
        if _call_name(node) not in _THROUGH:
            return False
        return any(_names_a_scope(arg) for arg in node.args)
    if isinstance(node, ast.Attribute):
        return _is_word(node.attr)
    return isinstance(node, ast.Name) and _is_word(node.id)


def _is_super_init(node: ast.Call) -> bool:
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "__init__"
        and isinstance(func.value, ast.Call)
        and _call_name(func.value) == "super"
    )


def _is_text_function(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return function.name in _TEXT_FUNCTIONS or function.name.endswith(_TEXT_FUNCTION_ENDS)


@dataclass
class _Function:
    """What one function's body holds: the last line an error text names each name on,
    and each assignment outside one, as (targets, line, value)."""

    named: dict[str, int] = field(default_factory=dict)
    bound: list[tuple[list[str], int, ast.expr]] = field(default_factory=list)


@dataclass
class _Scan:
    """One pass over a module: `found` holds each formatted value of an error text that
    names a scope raw, once."""

    found: dict[int, ast.FormattedValue] = field(default_factory=dict)
    enclosing: list[_Function] = field(default_factory=list)

    def visit(self, node: ast.AST, error: bool = False, error_class: bool = False) -> None:
        """Read `node`: `error` inside an error text's place, `error_class` inside a class
        whose name ends in `Error`."""
        if _is_logging(node):
            return
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            self._function(node, error or _is_text_function(node), error_class)
        elif isinstance(node, ast.ClassDef):
            self._children(node, error, node.name.endswith("Error"))
        elif isinstance(node, ast.Raise):
            if node.exc is not None:
                self.visit(node.exc, True, error_class)
            if node.cause is not None:
                self.visit(node.cause, error, error_class)
        elif isinstance(node, ast.Call):
            name = _call_name(node)
            builds = name in _BUILDERS or name.endswith(_BUILDER_ENDS)
            builds = builds or (error_class and _is_super_init(node))
            self.visit(node.func, error, error_class)
            for argument in (*node.args, *(keyword.value for keyword in node.keywords)):
                self.visit(argument, error or builds, error_class)
        else:
            self._other(node, error)
            self._children(node, error, error_class)

    def _children(self, node: ast.AST, error: bool, error_class: bool) -> None:
        for child in ast.iter_child_nodes(node):
            self.visit(child, error, error_class)

    def _other(self, node: ast.AST, error: bool) -> None:
        if error and isinstance(node, ast.FormattedValue) and _names_a_scope(node.value):
            self.found[id(node)] = node
        elif error and isinstance(node, ast.Name):
            for function in self.enclosing:
                function.named[node.id] = max(function.named.get(node.id, 0), node.lineno)
        elif not error and self.enclosing and isinstance(node, _ASSIGNMENTS):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [target.id for target in targets if isinstance(target, ast.Name)]
            if names and node.value is not None:
                self.enclosing[-1].bound.append((names, node.lineno, node.value))

    def _function(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef, error: bool, error_class: bool
    ) -> None:
        """Read a function, then the value of each of its locals that an error text of
        it names on a later line."""
        function = _Function()
        self.enclosing.append(function)
        self._children(node, error, error_class)
        self.enclosing.pop()
        outer, self.enclosing = self.enclosing, []  # a local's own names pass nothing on
        for names, line, value in function.bound:
            if any(function.named.get(name, 0) > line for name in names):
                self.visit(value, True)
        self.enclosing = outer


def _raw_names(source: str) -> list[ast.FormattedValue]:
    """The formatted values of `source`'s error texts that name a scope raw, each once."""
    scan = _Scan()
    scan.visit(ast.parse(source))
    return sorted(scan.found.values(), key=lambda value: (value.lineno, value.col_offset))


def _counts() -> dict[str, int]:
    out: dict[str, int] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("server/cli/"):
            continue
        count = len(_raw_names(path.read_text(encoding="utf-8")))
        if count:
            out[rel] = count
    return out


def test_no_new_refusal_text_writes_a_scope_name_raw() -> None:
    """Fails when an error text formats an org, a namespace, a branch, a repository, a
    collection or a subject outside `quoted_name`, `quoted_scope` and `shown_name` in a
    file whose baseline does not count it, and when a count fell and the baseline was
    not lowered."""
    report = ratchet.compare(BASELINE, _counts())
    assert not report.regressions, (
        "an error text formats a scope name outside quoted_name, quoted_scope and "
        f"shown_name (server.core.listed_names): {report.regressions}"
    )
    assert not report.decreases, f"lower BASELINE to match: {report.decreases}"


def test_the_scan_counts_each_shape_and_skips_a_quoted_name() -> None:
    """Fails when the scan drops one of the places an error text stands in, stops
    reading a formatted value through one of its forms, or counts a name a quoting call
    wrote, a name inside another call or an operator expression, a logging call's
    argument or a name under another word."""
    src = """
class OrgGoneError(LoomServerError):
    def __init__(self, org):
        super().__init__(f"org {org!r} is gone", org=org)


class Plain:
    def __init__(self, org):
        super().__init__(f"not an error class: {org}")


def refusal(subject, where):
    return f"No access: {subject or 'this token'} cannot read {where}"


def quoted_refusal(subject, where):
    return f"No access: {quoted_name(subject) if subject else 'this token'}"


def label(org):
    return f"not an error text: {org}"


async def handler(input, caller, auth, row, refused, owner):
    org, namespaces = input.org, input.namespaces
    if a:
        raise PermissionError(f"bare {org}")
    if b:
        raise PermissionError(f"repr {namespaces[0]!r}")
    if c:
        raise await scope_refusal(f"an attribute {input.from_namespace}", role, org)
    if d:
        raise ValidationError(f"a join {', '.join(sorted(input.repos))}")
    if e:
        raise ValidationError(f"an element {', '.join(str(ns) for ns in refused)}")
    refusal = f"{caller!r} cannot update the scope"
    if f:
        raise AuthInsufficientError(unwielded_note(refusal, noted, auth))
    where = "the token's own org" if own else f"org {org!r}"
    message = f"cannot act in {where}"
    if g:
        raise HTTPException(status_code=403, detail={"message": message})
    if h:
        return _err(404, "NOT_FOUND", f"no branch {input.branch if input else 'main'}")
    if i:
        raise ValidationError(
            f"{quoted_name(org)} {quoted_scope(org, input.namespace)} {shown_name(org)}"
        )
    if j:
        raise ValidationError(f"another word {owner} {refused} {row['namespace']}")
    if k:
        raise ValidationError("a format text {}".format(org))
    if m:
        raise ValidationError(f"a constant {NAMESPACE_PREFIX} {limits.ORG_BYTES}")
    if n:
        raise ValidationError(f"another call {repr(org)} {input.namespace.strip()}")
    if p:
        raise ValidationError(f"an operator {org + '/' + input.namespace}")
    log.warning("kept in the log: %s", PermissionError(f"{org}/{input.namespace}"))
    unused = f"never passed on {org}"
    return unused
"""
    found = _raw_names(src)
    assert [ast.unparse(value.value) for value in found] == [
        "org",  # super().__init__ of an Error class
        "subject or 'this token'",  # the builder function, through `or`
        "org",  # bare
        "namespaces[0]",  # repr, through a subscript
        "input.from_namespace",  # an attribute
        "', '.join(sorted(input.repos))",  # a join
        "', '.join((str(ns) for ns in refused))",  # the element of a comprehension
        "caller",  # the local passed on
        "input.branch if input else 'main'",  # a route helper, through a conditional
    ]


def test_the_scan_reads_a_local_only_where_the_error_names_it_later() -> None:
    """Fails when a local's text is counted for an error raised before the local is
    bound, or is not counted when a later error formats the local into its own text."""
    src = """
def early(org):
    if a:
        raise ValidationError(message)
    message = f"bound after the raise {org}"


def late(org):
    where = f"org {org!r}"
    raise ValidationError(f"cannot act in {where}")
"""
    assert [value.lineno for value in _raw_names(src)] == [9]
