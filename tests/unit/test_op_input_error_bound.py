"""The validation of one op input or route body builds at most `ERRORS_BUILT_MAX`
errors. A route body is the declared body of a route that is not an op.

A list whose items can be refused states a maximum length or stops at its first
invalid item (`Field(fail_fast=True)`); an object of typed keys or values, a set, a
frozenset and a variable tuple always stop there; and an object that takes no unknown
key, the body itself or one nested in it, is a `ClosedModel`.
The registry cases read every op's input model, and the declared body of every other
route of the server, through its field annotations and compute the most errors it can
build; the transport cases send refused calls through the real router and the real MCP
tool call, and refused route bodies through the real administration routers, and count
what the refusal holds."""

from __future__ import annotations

import math
from dataclasses import dataclass, field, is_dataclass
from types import NoneType, UnionType
from typing import (
    Annotated,
    Any,
    ForwardRef,
    Literal,
    TypeAliasType,
    Union,
    get_args,
    get_origin,
    is_typeddict,
)

import annotated_types
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, ValidationError
from pydantic.fields import FieldInfo
from pydantic.types import FailFast

from server.core.errors import ERRORS_LISTED, register_exception_handler
from server.core.input_bounds import ERRORS_BUILT_MAX, UNKNOWN_KEYS_NAMED, ClosedModel
from server.core.naming import MINT_NAMESPACES_MAX
from server.identity.api.models import (
    NamespaceRetrievalDefaults,
    NamespaceSnapshotOutput,
    _SnapshotMemoryRow,
)
from server.identity.app import admin_account_routes as account_routes
from server.insights.api import models_cell_admin
from server.insights.app import admin_models
from server.insights.app.admin_routes import admin_router, org_admin_router
from server.knowledge.api.models_sources import KnowledgeSourceCrawlSubject
from server.memory.api.models_apply import ApplyRowRef
from server.memory.api.models_bulk import _BulkSetEntry
from server.memory.api.models_crud import MemorySetInput
from server.operations.base import GRANT_ROLES
from server.operations.registry import ALL_OPERATIONS
from server.settings import settings
from tests.unit.nesting_transports import IDENT, Transports, probe, wire
from tests.unit.test_admission import _routes

_REAL = {op.name: op for op in ALL_OPERATIONS}
_SETS = (set, frozenset)
_LISTS = (list, *_SETS)
_FAIL_FAST = "Field(fail_fast=True): only a list checks its maximum before its items"
_MAXIMUM_OR_FAIL_FAST = "max_length or Field(fail_fast=True)"


@dataclass(frozen=True)
class _Collection:
    """One list or object declaration whose items can be refused."""

    where: str
    kind: str
    max_length: int | None
    fail_fast: bool

    @property
    def missing(self) -> str:
        """What the declaration has to add, or empty when it states its bound."""
        if self.fail_fast:
            return ""
        if self.kind != "list":
            return _FAIL_FAST
        return "" if self.max_length is not None else _MAXIMUM_OR_FAIL_FAST


@dataclass
class _Walk:
    """What a walk found: the collections that can refuse an item and the models that
    refuse unknown keys."""

    collections: set[_Collection] = field(default_factory=set)
    closed: set[type[BaseModel]] = field(default_factory=set)


def _stated(metadata: tuple[Any, ...]) -> tuple[int | None, bool]:
    """The maximum length and the `fail_fast` a field's or an `Annotated`'s metadata states."""
    max_length, fail_fast = None, False
    for item in metadata:
        if isinstance(item, FieldInfo):
            inner_max, inner_fast = _stated(tuple(item.metadata))
            max_length = inner_max if inner_max is not None else max_length
            fail_fast = fail_fast or inner_fast
        elif isinstance(item, annotated_types.MaxLen | annotated_types.Len):
            max_length = item.max_length if item.max_length is not None else max_length
        elif isinstance(item, FailFast):
            fail_fast = fail_fast or item.fail_fast
    return max_length, fail_fast


def _plain(kind: Any) -> Any:
    """`kind` without its `Annotated` wrappers and alias names."""
    while True:
        if isinstance(kind, TypeAliasType):
            kind = kind.__value__
        elif get_origin(kind) is Annotated:
            kind = get_args(kind)[0]
        else:
            return kind


def _free_form(kind: Any) -> bool:
    """Whether `kind` takes any value, so its validation refuses none: `Any` or `object`."""
    plain = _plain(kind)
    return plain is Any or plain is object


def _declarer(model: type[BaseModel], name: str) -> str:
    """The class that declares field `name` of `model`: the one a failure names."""
    for cls in model.__mro__:
        if name in vars(cls).get("__annotations__", {}):
            return f"{cls.__module__}.{cls.__name__}"
    return f"{model.__module__}.{model.__name__}"


def _model_errors(model: type[BaseModel], path: tuple[type[BaseModel], ...], walk: _Walk) -> float:
    """The most errors one object of `model` can build: those of its fields, and for a
    closed model one more for each field (a required one missing) and for each unknown
    key it names."""
    total: float = 0
    for name, info in model.model_fields.items():
        where = f"{_declarer(model, name)}.{name}"
        total += _errors(info.annotation, tuple(info.metadata), (*path, model), where, walk)
    if model.model_config.get("extra") == "forbid":
        walk.closed.add(model)
        if not issubclass(model, ClosedModel):
            return math.inf
        total += len(model.model_fields) + UNKNOWN_KEYS_NAMED
    return max(total, 1)


def _collection_errors(
    kind: str, item_errors: float, metadata: tuple[Any, ...], where: str, walk: _Walk
) -> float:
    """The most errors a collection can build whose item builds `item_errors`: one
    item's when it stops at its first invalid item, else its maximum of them. An object
    or a set counts its items as each validates, so its maximum bounds nothing."""
    max_length, fail_fast = _stated(metadata)
    walk.collections.add(_Collection(where, kind, max_length, fail_fast))
    if fail_fast:
        return item_errors
    if kind != "list" or max_length is None:
        return math.inf
    return max(item_errors * max_length, 1)


def _errors(
    kind: Any,
    metadata: tuple[Any, ...],
    path: tuple[type[BaseModel], ...],
    where: str,
    walk: _Walk,
) -> float:
    """The most errors a value declared as `kind` can build: 1 for a scalar, a closed
    set of values, or a list, a tuple or an object of free-form items, the sum of the
    arms of a union and of the positions of a fixed tuple. `metadata` is what the field,
    or the `Annotated` around `kind`, states for it. A shape it cannot count fails by
    name: one it does not read, and a model that holds itself, whose levels multiply."""
    if isinstance(kind, TypeAliasType):
        return _errors(kind.__value__, metadata, path, where, walk)
    origin = get_origin(kind)
    if origin is Annotated:
        inner, *own = get_args(kind)
        return _errors(inner, (*metadata, *own), path, where, walk)
    if origin in (Union, UnionType):
        arms = [arm for arm in get_args(kind) if arm is not NoneType]
        # A bound stated on a field reaches the collection only when it is the one arm
        # beside None: on a wider union it is checked after the arms have validated.
        passed = metadata if len(arms) == 1 else ()
        return sum(_errors(arm, passed, path, where, walk) for arm in arms)
    if origin is Literal:
        return 1
    if origin is tuple and get_args(kind)[1:] != (Ellipsis,):
        return sum(
            _errors(arm, (), path, f"{where}[{position}]", walk)
            for position, arm in enumerate(get_args(kind))
        )
    if kind in _SETS:
        # A bare set holds free-form items.
        return _collection_errors(kind.__name__, 1, metadata, where, walk)
    if origin in _LISTS or origin is tuple:
        item = get_args(kind)[0]
        # A list or a tuple of free-form items refuses none of them; a set can.
        if origin not in _SETS and _free_form(item):
            return 1
        item_errors = _errors(item, (), path, where + "[]", walk)
        # Named by its kind: only a list checks its maximum before its items.
        return _collection_errors(origin.__name__, item_errors, metadata, where, walk)
    if origin is dict:
        key, value = get_args(kind)
        if key is str and _free_form(value):
            return 1
        entry_errors: float = 0 if key is str else _errors(key, (), path, where + "{key}", walk)
        if not _free_form(value):
            entry_errors += _errors(value, (), path, where + "{}", walk)
        return _collection_errors("object", entry_errors, metadata, where, walk)
    unread = origin is not None or is_typeddict(kind) or is_dataclass(kind)
    unread = unread or isinstance(kind, str | ForwardRef)
    assert not unread, f"{where}: {kind!r} is a shape this walk does not read"
    if isinstance(kind, type) and issubclass(kind, BaseModel):
        assert kind not in path, (
            f"{where}: {kind.__name__} holds itself, a shape this walk does not count"
        )
        return _model_errors(kind, path, walk)
    return 1


def _route_bodies() -> dict[str, FieldInfo]:
    """The declared body of every route of the server that is not an op route, by
    `"<METHODS> <path>"`. A router a setting attaches is read from its router, since the
    app holds it only where that setting is on."""
    from server.auth import device, oauth, platform_signin, scim_routes
    from server.identity.app import agent_claim, password_link
    from server.main import app

    op_paths = {op.http_path for op in ALL_OPERATIONS}
    attached_by_a_setting = (
        oauth.router,
        oauth.connect_router,
        platform_signin.router,
        device.router,
        agent_claim.router,
        password_link.router,
        scim_routes.router,
    )
    by_setting = [route for router in attached_by_a_setting for route in router.routes]
    served = _routes([*app.routes, *by_setting])
    return {
        f"{','.join(sorted(route.methods))} {route.path}": route.body_field.field_info
        for route in served
        if isinstance(route, APIRoute) and route.path not in op_paths and route.body_field
    }


def _walked() -> tuple[dict[str, float], _Walk]:
    """The estimate of every op's input, by the op's name, and of every other route's
    declared body, by its route, and what the walk of all of them found."""
    walk = _Walk()
    estimates = {op.name: _model_errors(op.input_model, (), walk) for op in ALL_OPERATIONS}
    for route, info in _route_bodies().items():
        estimates[route] = _errors(info.annotation, tuple(info.metadata), (), route, walk)
    return estimates, walk


_ESTIMATES, _FOUND = _walked()


def test_a_collection_that_can_refuse_an_item_states_a_maximum_or_stops_at_its_first_invalid_item() -> (
    None
):
    """Fails when a list of an op input, or of a route's declared body, whose items can
    be refused states neither `max_length` nor `fail_fast`, or an object of typed keys or
    values, a set, a frozenset or a variable tuple has no `fail_fast`."""
    unbounded = sorted(
        f"{declared.where} ({declared.kind}): add {declared.missing}"
        for declared in _FOUND.collections
        if declared.missing
    )
    assert not unbounded, "\n".join(unbounded)


def test_an_object_that_takes_no_unknown_key_is_a_closed_model() -> None:
    """Fails when a model reachable from an op input, or a route's declared body or a
    model reachable from it, refuses unknown keys without the bound on how many it
    names."""
    unbounded = sorted(
        f"{model.__module__}.{model.__name__}: take ClosedModel (server/core/input_bounds.py) "
        "as its base"
        for model in _FOUND.closed
        if not issubclass(model, ClosedModel)
    )
    assert not unbounded, "\n".join(unbounded)


def test_no_op_input_or_route_body_can_build_more_errors_than_the_ceiling() -> None:
    """Fails when the declarations of an op's input, or of a route's declared body, let
    one validation build more than `ERRORS_BUILT_MAX` errors: a collection or a closed
    object with no bound, or stated maxima that multiply past it, where the list with
    the largest maximum on the path takes `fail_fast`."""
    over = sorted(
        f"{name}: {'no bound' if math.isinf(errors) else int(errors)}"
        for name, errors in _ESTIMATES.items()
        if errors > ERRORS_BUILT_MAX
    )
    assert not over, f"over {ERRORS_BUILT_MAX} errors:\n" + "\n".join(over)


def _keyed(count: int) -> dict[str, int]:
    """An object of `count` keys, none of them a field of any model, each a number."""
    return {f"k{index}": 0 for index in range(count)}


def _required(model: type[BaseModel]) -> int:
    return sum(info.is_required() for info in model.model_fields.values())


@dataclass(frozen=True)
class _Refused:
    """A call with one collection invalid in every item: the op, its arguments, the
    collection's field, the items of it a refusal may name, and the errors the refusal
    holds (`built`) or their bound (`at_most`)."""

    op: str
    arguments: dict[str, Any]
    collection: str
    items: set[Any]
    built: int | None = None
    at_most: int = 0
    listed: tuple[dict[str, Any], ...] = ()


# More invalid items than a refusal lists.
_MANY = ERRORS_LISTED + 2
_WRONG_TEXT = {"type": "string_type", "msg": "Input should be a valid string"}
_DEFAULTS_FIELDS = len(NamespaceRetrievalDefaults.model_fields)
# Two keys more than a closed object names one by one: its fields and `UNKNOWN_KEYS_NAMED`.
_DEFAULTS_KEYS = _DEFAULTS_FIELDS + UNKNOWN_KEYS_NAMED + 2
# More unknown keys than a closed model names, on an object that holds no field.
_UNKNOWN = _keyed(UNKNOWN_KEYS_NAMED + 2)
_REFUSED = [
    _Refused(
        "memory.set",
        {**IDENT, "memory_key": "k", "value": "v", "tags": list(range(_MANY))},
        collection="tags",
        items={0},
        built=1,
        listed=({**_WRONG_TEXT, "loc": ["tags", 0]},),
    ),
    _Refused(
        "memory.aggregate",
        {**IDENT, "group_by": ["tag"], "filter": _keyed(_MANY)},
        collection="filter",
        items={"k0"},
        built=1,
        listed=({**_WRONG_TEXT, "loc": ["filter", "k0"]},),
    ),
    _Refused(
        "code.callers",
        {**IDENT, "symbol_id": "f", "pr_files": _keyed(_MANY)},
        collection="pr_files",
        items={"k0"},
        built=1,
        listed=({**_WRONG_TEXT, "loc": ["pr_files", "k0"]},),
    ),
    _Refused(
        "namespace.restore",
        {"org": "o", "target_namespace": "n", "payload": {"memories": [{}] * _MANY}},
        collection="memories",
        items={0},
        # The first row's required fields and the payload's own beside `memories`.
        built=_required(_SnapshotMemoryRow) + _required(NamespaceSnapshotOutput) - 1,
    ),
    _Refused(
        "namespace.register",
        {
            "org": "o",
            "namespace": "n",
            "owner_email": "a@b.c",
            "retrieval_defaults": _keyed(_DEFAULTS_KEYS),
        },
        collection="retrieval_defaults",
        items=set(),
        built=1,
        listed=(
            {
                "type": "too_many_keys",
                "loc": ["retrieval_defaults"],
                "msg": f"Object should have at most {_DEFAULTS_FIELDS} keys, not {_DEFAULTS_KEYS}",
                "ctx": {"max_keys": _DEFAULTS_FIELDS, "keys": _DEFAULTS_KEYS},
            },
        ),
    ),
    _Refused(
        "memory.consolidate_apply",
        {**IDENT, "clusters": [{"members": [{}] * 1000}] * 50},
        collection="members",
        items={0},
        at_most=1000,
    ),
    _Refused(
        "knowledge.query",
        {
            "org": "o",
            "namespace": "n",
            "datasets": [{"source_uri": "u", "dataset_id": "d"}],
            "where": [{"column": {"column": "c"}, "op": "in", "values": [[]] * 1000}] * 32,
        },
        collection="values",
        items={0},
        at_most=1000,
    ),
    _Refused(
        "memory.apply",
        {**IDENT, "action": "expire", "reason": "r", "target": {"rows": [_UNKNOWN] * 1000}},
        collection="rows",
        items={0},
        built=len(_UNKNOWN) + _required(ApplyRowRef),
    ),
    _Refused(
        "knowledge.source.add",
        {
            "org": "o",
            "namespace": "n",
            "name": "s",
            "kind": "web",
            "crawl_options": {"directory_subject": "d@b.c", "subjects": [_UNKNOWN] * 2000},
        },
        collection="subjects",
        items={0},
        built=len(_UNKNOWN) + _required(KnowledgeSourceCrawlSubject),
    ),
    _Refused(
        "knowledge.source.set_rules",
        {
            "org": "o",
            "namespace": "n",
            "name": "s",
            "add": [{"kind": "thread", "value": _keyed(_MANY)}],
        },
        collection="value",
        items={"k0"},
        built=1,
        listed=({**_WRONG_TEXT, "loc": ["add", 0, "value", "k0"]},),
    ),
]

# The declarations that state `fail_fast` inside the annotation: on an item of a list,
# on one arm of a wider union and on an arm of an object's value. Each is the op, the
# field, a call whose collection is invalid in every item, and the errors of its first
# invalid item, where a union adds one for its other arm.
_STATED_INSIDE: list[tuple[str, str, dict[str, Any], int]] = [
    ("code.tests_for", "facets", {**IDENT, "facets": [_keyed(_MANY)]}, 1),
    (
        "knowledge.update_metadata",
        "hidden_visible",
        {"org": "o", "namespace": "n", "source_uri": "u", "hidden_visible": list(range(_MANY))},
        2,
    ),
    (
        "memory.set_from_messages",
        "record_schema",
        {
            **IDENT,
            "messages": [{"content": "c"}],
            "memory_key": "k",
            "record_schema": {"k": list(range(_MANY))},
        },
        2,
    ),
]


def _items_named(errors: list[Any], collection: str) -> set[Any]:
    """The items of the field `collection` that the errors' paths name."""
    named = set()
    for error in errors:
        loc = list(error["loc"])
        if collection in loc[:-1]:
            named.add(loc[loc.index(collection) + 1])
    return named


def _refusal(model: type[BaseModel], value: Any) -> ValidationError:
    with pytest.raises(ValidationError) as refused:
        model.model_validate(value)
    return refused.value


class _Ran(BaseModel):
    ran: bool = True


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The real input model of each op the cases call, behind both transports."""
    ran: list[str] = []

    async def _run(_inp: Any) -> _Ran:
        ran.append("ran")
        return _Ran()

    ops = {
        name: probe(
            "test.errors_" + name.replace(".", "_"),
            _REAL[name].input_model,
            _Ran,
            _run,
            writes=False,
        )
        for name in sorted({case.op for case in _REFUSED} | {"memory.touch"})
    }
    return {"ops": ops, "ran": ran, "wired": wire(monkeypatch, list(ops.values()))}


def _answers(wired: Transports, op: Any, body: dict[str, Any]) -> list[dict[str, Any]]:
    """What the HTTP 422 and the MCP tool error say of the refused call."""
    over_http, over_mcp = wired.post(op, body), wired.call(op, body)
    assert over_http.status_code == 422, over_http.text
    detail = over_http.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert over_mcp["isError"] is True, over_mcp
    assert over_mcp["structuredContent"]["code"] == "VALIDATION_FAILED"
    return [detail, over_mcp["structuredContent"]]


@pytest.mark.parametrize("case", _REFUSED, ids=[case.op for case in _REFUSED])
def test_a_refusal_holds_the_errors_of_the_first_invalid_item(
    served: dict[str, Any], case: _Refused
) -> None:
    """Fails when a collection that stops at its first invalid item answers an error of
    a later item, when a closed object names its keys past its bound, or when either
    transport counts more errors than the model's own refusal."""
    refused = _refusal(_REAL[case.op].input_model, case.arguments)
    built = refused.error_count()
    if case.built is None:
        assert built <= case.at_most
    else:
        assert built == case.built
    assert _items_named(refused.errors(), case.collection) == case.items
    for answer in _answers(served["wired"], served["ops"][case.op], case.arguments):
        errors = answer["errors"]
        assert len(errors) + answer.get("errors_more", 0) == built
        assert len(errors) == min(built, ERRORS_LISTED)
        assert _items_named(errors, case.collection) <= case.items
        if case.listed:
            assert errors == list(case.listed)
    assert served["ran"] == []


@dataclass(frozen=True)
class _RefusedBody:
    """A body of an administration route with one collection invalid in every item
    beside the route's required fields: the route, its body model, the body, the
    collection's field, the first item of it and the error that item answers."""

    route: str
    model: type[BaseModel]
    body: dict[str, Any]
    collection: str
    first: Any = 0
    error: dict[str, str] = field(default_factory=lambda: _WRONG_TEXT)


_NOT_TEXT = [0] * _MANY
_BOT = {"name": "b", "org": "o"}
_REFUSED_BODIES = [
    _RefusedBody(
        "token.mint",
        admin_models.TokenMintInput,
        {"org": "o", "namespaces": _NOT_TEXT},
        "namespaces",
    ),
    _RefusedBody(
        "token.mint",
        admin_models.TokenMintInput,
        {"org": "o", "namespaces": ["n"], "roles": _NOT_TEXT},
        "roles",
    ),
    _RefusedBody(
        "token.mint",
        admin_models.TokenMintInput,
        {"org": "o", "ns_roles": _keyed(_MANY)},
        "ns_roles",
        first="k0",
    ),
    _RefusedBody(
        "consumers",
        admin_models.ConsumersInput,
        {"windows_seconds": ["x"] * _MANY},
        "windows_seconds",
        error={
            "type": "int_parsing",
            "msg": "Input should be a valid integer, unable to parse string as an integer",
        },
    ),
    _RefusedBody(
        "sso.adopt", account_routes.AdoptInput, {"domain": "acme.io", "skip": _NOT_TEXT}, "skip"
    ),
    _RefusedBody(
        "bots.create",
        account_routes.BotInput,
        {**_BOT, "namespace_roles": _NOT_TEXT},
        "namespace_roles",
    ),
    _RefusedBody(
        "bots.create",
        account_routes.BotInput,
        {**_BOT, "namespace_roles": ["n=writer"], "claims": _NOT_TEXT},
        "claims",
    ),
]
_REFUSED_BODY_IDS = [f"{case.route} {case.collection}" for case in _REFUSED_BODIES]

# A route whose body takes no unknown key, its body model and the model's required fields.
_CLOSED_BODIES: list[tuple[str, type[BaseModel], dict[str, Any]]] = [
    ("sso.adopt", account_routes.AdoptInput, {"domain": "acme.io"}),
    ("sso.link", account_routes.LinkInput, {"email": "a@acme.io", "org": "o", "namespace": "n"}),
    ("sso.unlink", account_routes.EmailInput, {"email": "a@acme.io"}),
    ("bots.create", account_routes.BotInput, {**_BOT, "namespace_roles": ["n=writer"]}),
    ("bots.disable", account_routes.NameInput, {"name": "b"}),
    ("bots.provision_agent", account_routes.ProvisionAgentInput, {"name": "b", "agent": "a"}),
    ("revoke_subject", account_routes.RevokeSubjectInput, {"org": "o", "subject": "user:a"}),
]


def _administration() -> TestClient:
    """The administration routers behind the app's own refusal handler."""
    app = FastAPI()
    register_exception_handler(app)
    for router in (admin_router, org_admin_router, account_routes.router):
        app.include_router(router)
    return TestClient(app)


@pytest.fixture
def administration(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The administration routes with auth off. No case sends a body that validates,
    so no handler runs."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    return _administration()


@pytest.mark.parametrize("case", _REFUSED_BODIES, ids=_REFUSED_BODY_IDS)
def test_a_refused_route_body_holds_the_errors_of_its_first_invalid_item(
    administration: TestClient, case: _RefusedBody
) -> None:
    """Fails when a list or an object of a route's declared body that states no maximum
    answers an error of an item after its first invalid one, or the model's own refusal
    counts more than that item's."""
    assert _refusal(case.model, case.body).error_count() == 1
    answer = administration.post("/v1/admin/" + case.route, json=case.body)
    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"] == [{**case.error, "loc": ["body", case.collection, case.first]}]


@pytest.mark.parametrize(
    ("route", "model", "required"), _CLOSED_BODIES, ids=[route for route, _, _ in _CLOSED_BODIES]
)
def test_a_route_body_that_takes_no_unknown_key_answers_one_error_past_its_bound(
    administration: TestClient, route: str, model: type[BaseModel], required: dict[str, Any]
) -> None:
    """Fails when a route body that takes no unknown key names fewer of them than
    `UNKNOWN_KEYS_NAMED`, or answers more than the one `too_many_keys` error at its own
    path past that."""
    # Every field of the model, each valid: the bound counts keys, and an invalid field
    # adds its own error.
    body = model.model_validate(required).model_dump(mode="json")
    fields = len(model.model_fields)
    named = administration.post("/v1/admin/" + route, json={**body, **_keyed(UNKNOWN_KEYS_NAMED)})
    assert named.status_code == 422, named.text
    assert [(error["type"], error["loc"]) for error in named.json()["detail"]] == [
        ("extra_forbidden", ["body", f"k{index}"]) for index in range(UNKNOWN_KEYS_NAMED)
    ]
    keys = fields + UNKNOWN_KEYS_NAMED + 1
    over = administration.post("/v1/admin/" + route, json={**body, **_keyed(keys - fields)})
    assert over.status_code == 422, over.text
    noun = "key" if fields == 1 else "keys"
    assert over.json()["detail"] == [
        {
            "type": "too_many_keys",
            "loc": ["body"],
            "msg": f"Object should have at most {fields} {noun}, not {keys}",
            "ctx": {"max_keys": fields, "keys": keys},
        }
    ]


@pytest.mark.parametrize("case", _REFUSED_BODIES, ids=_REFUSED_BODY_IDS)
def test_the_gate_answers_before_a_route_body_is_validated(
    monkeypatch: pytest.MonkeyPatch, case: _RefusedBody
) -> None:
    """Fails when a route validates its body before its gate has admitted the caller: a
    refused body sent with no token answers the body's 422, where the gate answers 401."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    answer = _administration().post("/v1/admin/" + case.route, json=case.body)
    assert answer.status_code == 401, answer.text


def test_every_cell_administration_model_names_each_unknown_key_up_to_its_bound() -> None:
    """Fails when a model of a cell administration body names fewer unknown keys than
    its fields and `UNKNOWN_KEYS_NAMED`, or builds more than one error past that."""
    models = [model for model in _FOUND.closed if model.__module__ == models_cell_admin.__name__]
    assert models
    for model in models:
        most = len(model.model_fields) + UNKNOWN_KEYS_NAMED
        named = [error["type"] for error in _errors_of(model, _keyed(most))]
        assert named.count("extra_forbidden") == most, model.__name__
        over = [error["type"] for error in _errors_of(model, _keyed(most + 1))]
        assert over == ["too_many_keys"], model.__name__


# A refused body of a route, its model and the errors it builds: every field of
# `token.mint` invalid, and as many unknown keys as `bots.disable` names one by one
# beside its missing field.
_BUILT_BY_ROUTE: list[tuple[str, type[BaseModel], dict[str, Any], int]] = [
    (
        "POST /v1/admin/token.mint",
        admin_models.TokenMintInput,
        {
            "name": 0,
            "namespaces": [0],
            "roles": [0],
            "ns_roles": {"k": 0},
            "consumer": 0,
            "ttl_seconds": "x",
            "saves_to": 0,
        },
        len(admin_models.TokenMintInput.model_fields),
    ),
    (
        "POST /v1/admin/bots.disable",
        account_routes.NameInput,
        _keyed(len(account_routes.NameInput.model_fields) + UNKNOWN_KEYS_NAMED),
        2 * len(account_routes.NameInput.model_fields) + UNKNOWN_KEYS_NAMED,
    ),
]


def test_the_estimate_is_not_below_what_validation_builds() -> None:
    """Fails when the estimate the ceiling is held against undercounts: a refused body
    builds more errors than the estimate of its op or of its route, a collection that
    states `fail_fast` inside its annotation builds more than its first invalid item's
    errors or than the estimate of its field, or a closed model sent its fields and
    `UNKNOWN_KEYS_NAMED` keys, all unknown, builds more than the model's estimate."""
    for case in _REFUSED:
        built = _refusal(_REAL[case.op].input_model, case.arguments).error_count()
        assert built <= _ESTIMATES[case.op], case.op
    for route, model, body, errors in _BUILT_BY_ROUTE:
        built = _refusal(model, body).error_count()
        assert built == errors, route
        assert built <= _ESTIMATES[route], route
    for op, name, arguments, first in _STATED_INSIDE:
        stated = _REAL[op].input_model
        built = _refusal(stated, arguments).error_count()
        assert built == first, op
        assert built <= _declared(stated, name)[0] <= _ESTIMATES[op], op
    for model in (ApplyRowRef, KnowledgeSourceCrawlSubject):
        most = len(model.model_fields) + UNKNOWN_KEYS_NAMED
        built = _refusal(model, _keyed(most)).error_count()
        assert built == most + _required(model)
        assert built <= _model_errors(model, (), _Walk()), model.__name__


_HELD = 4


class _Stated(BaseModel):
    """Each kind of collection with a maximum and no `fail_fast`."""

    listed: list[str] = Field(default_factory=list, max_length=_HELD)
    held: set[str] = Field(default_factory=set, max_length=_HELD)
    frozen: frozenset[str] = Field(default_factory=frozenset, max_length=_HELD)
    row: tuple[str, ...] = Field(default=(), max_length=_HELD)


class _Stopped(BaseModel):
    """The same collections, each with `fail_fast` beside its maximum."""

    listed: list[str] = Field(default_factory=list, max_length=_HELD, fail_fast=True)
    held: set[str] = Field(default_factory=set, max_length=_HELD, fail_fast=True)
    frozen: frozenset[str] = Field(default_factory=frozenset, max_length=_HELD, fail_fast=True)
    row: tuple[str, ...] = Field(default=(), max_length=_HELD, fail_fast=True)


def _declared(model: type[BaseModel], name: str) -> tuple[float, list[str]]:
    """The estimate of field `name` of `model`, and what the walk asks its collection to add."""
    info = model.model_fields[name]
    walk = _Walk()
    errors = _errors(info.annotation, tuple(info.metadata), (), name, walk)
    return errors, sorted(declared.missing for declared in walk.collections)


@pytest.mark.parametrize(
    ("name", "built", "estimate", "missing"),
    [
        ("listed", 1, _HELD, ""),
        ("held", 2 * _HELD, math.inf, _FAIL_FAST),
        ("frozen", 2 * _HELD, math.inf, _FAIL_FAST),
        ("row", 2 * _HELD, math.inf, _FAIL_FAST),
    ],
    ids=["list", "set", "frozenset", "tuple"],
)
def test_only_a_list_is_counted_by_its_maximum(
    name: str, built: int, estimate: float, missing: str
) -> None:
    """Fails when the walk counts a set, a frozenset or a variable tuple by its stated
    maximum, which each checks as its items validate, so the estimate would be below
    what validation builds. Each is asked for `fail_fast`, as an object is."""
    wrong = list(range(2 * _HELD))
    assert _refusal(_Stated, {name: wrong}).error_count() == built
    assert _declared(_Stated, name) == (estimate, [missing])
    assert _refusal(_Stopped, {name: wrong}).error_count() == 1
    assert _declared(_Stopped, name) == (1, [""])


class _Shaped(BaseModel):
    """One field for each other shape the walk reads: an object and a set of free-form
    items with a maximum, an object and a list of values declared `object`, a bound
    stated on a union of two collections, and `fail_fast` stated inside the annotation."""

    counted: dict[str, str] = Field(default_factory=dict, max_length=_HELD)
    loose: set[Any] = Field(default_factory=set, max_length=_HELD)
    loose_frozen: frozenset[Any] = Field(default_factory=frozenset, max_length=_HELD)
    bare: set = Field(default_factory=set, max_length=_HELD)
    loose_stopped: set[Any] = Field(default_factory=set, max_length=_HELD, fail_fast=True)
    any_value: dict[str, object] = Field(default_factory=dict)
    any_item: list[object] = Field(default_factory=list)
    either: list[str] | dict[str, str] = Field(default_factory=list, max_length=_HELD)
    inside_item: list[Annotated[dict[str, str], Field(fail_fast=True)]] = Field(
        default_factory=list, max_length=_HELD
    )
    inside_arm: Annotated[list[str], Field(fail_fast=True)] | Literal["all"] | None = None
    inside_value: dict[str, str | Annotated[list[str], Field(fail_fast=True)]] | None = Field(
        default=None, fail_fast=True
    )


@pytest.mark.parametrize(
    ("name", "estimate", "missing"),
    [
        ("counted", math.inf, [_FAIL_FAST]),
        ("loose", math.inf, [_FAIL_FAST]),
        ("loose_frozen", math.inf, [_FAIL_FAST]),
        ("bare", math.inf, [_FAIL_FAST]),
        ("loose_stopped", 1, [""]),
        ("any_value", 1, []),
        ("any_item", 1, []),
        ("either", math.inf, [_FAIL_FAST, _MAXIMUM_OR_FAIL_FAST]),
        ("inside_item", _HELD, ["", ""]),
        ("inside_arm", 2, [""]),
        ("inside_value", 2, ["", ""]),
    ],
    ids=[
        "object with a maximum",
        "set of free-form items",
        "frozenset of free-form items",
        "bare set",
        "set of free-form items that stops",
        "object of values declared object",
        "list of items declared object",
        "bound on a union of two collections",
        "fail_fast on an item of a list",
        "fail_fast on one arm of a union",
        "fail_fast on an arm of an object's value",
    ],
)
def test_the_walk_counts_each_declared_shape(
    name: str, estimate: float, missing: list[str]
) -> None:
    """Fails when the walk counts an object by its maximum, passes over a set of
    free-form items, which can still refuse one, asks an object or a list of values
    declared `object`, which refuses none, for a bound, lets a bound stated on a union
    of two collections reach an arm, or misses a `fail_fast` stated inside an
    annotation: on an item of a list, on one arm of a wider union, on an arm of an
    object's value."""
    assert _declared(_Shaped, name) == (estimate, missing)


class _Node(BaseModel):
    """A model that holds itself."""

    children: list[_Node] = Field(default_factory=list, max_length=_HELD)


def test_the_walk_refuses_a_shape_it_cannot_count() -> None:
    """Fails when the walk counts a model that holds itself once, where each level of it
    multiplies, or reads a name that is not resolved to a type as a scalar."""
    with pytest.raises(AssertionError, match=r"_Node\.children\[\]: _Node holds itself"):
        _model_errors(_Node, (), _Walk())
    for unresolved in (ForwardRef("Later"), "Later"):
        with pytest.raises(AssertionError, match="later: .* is a shape this walk does not read"):
            _errors(unresolved, (), (), "later", _Walk())


class _Two(ClosedModel):
    first: str
    second: int = 0


class _Holder(BaseModel):
    inner: _Two | None = None
    rows: list[_Two] = []


def _errors_of(model: type[BaseModel], value: Any) -> list[Any]:
    return _refusal(model, value).errors(include_url=False, include_input=False)


def test_a_closed_model_names_each_unknown_key_up_to_its_bound() -> None:
    """Fails when a closed model names fewer unknown keys than its fields and
    `UNKNOWN_KEYS_NAMED`, answers more than one error past that, or refuses an object
    of its fields."""
    most = len(_Two.model_fields) + UNKNOWN_KEYS_NAMED
    errors = _errors_of(_Two, _keyed(most))
    assert [error["type"] for error in errors].count("extra_forbidden") == most
    assert [error["loc"] for error in errors if error["type"] == "missing"] == [("first",)]
    assert len(errors) == most + 1
    over = {
        "type": "too_many_keys",
        "msg": f"Object should have at most 2 keys, not {most + 1}",
        "ctx": {"max_keys": 2, "keys": most + 1},
    }
    assert _errors_of(_Two, _keyed(most + 1)) == [{**over, "loc": ()}]
    nested = _errors_of(_Holder, {"inner": _keyed(most + 1), "rows": [{"first": "a"}]})
    assert nested == [{**over, "loc": ("inner",)}]
    assert _errors_of(_Holder, {"rows": [_keyed(most + 1)]}) == [{**over, "loc": ("rows", 0)}]
    assert [error["type"] for error in _errors_of(_Two, ["first"])] == ["model_type"]
    assert _Two.model_validate({"first": "a", "second": 1}).second == 1
    assert _Two.model_config.get("extra") == "forbid"


class _One(ClosedModel):
    only: str = ""


def test_a_closed_model_of_one_field_states_its_bound_as_one_key() -> None:
    """Fails when the error of a closed model that has one field counts that one field
    as `keys`: its message reads `at most 1 key`, and `ctx` holds the same numbers."""
    over = 1 + UNKNOWN_KEYS_NAMED + 1
    assert _errors_of(_One, _keyed(over)) == [
        {
            "type": "too_many_keys",
            "loc": (),
            "msg": f"Object should have at most 1 key, not {over}",
            "ctx": {"max_keys": 1, "keys": over},
        }
    ]


_UUID = "00000000-0000-4000-8000-00000000000"
_SNAPSHOT = {
    "snapshot_id": _UUID + "0",
    "org": "o",
    "source_namespace": "n",
    "created_at": "2020-01-01T00:00:00Z",
    "memory_count": 1,
    "type_count": 0,
    "grant_count": 0,
    "audit_tail_count": 0,
    "include_embeddings": False,
    "types": [],
    "grants": [],
    "audit_tail": [],
}
_ROW = {
    "memory_id": _UUID + "1",
    "agent": "a",
    "user_id": "-",
    "session_id": "-",
    "run_id": "",
    "memory_key": "k",
    "memory_type": "semantic",
    "value": '"v"',
    "confidence": 1.0,
    "source_trace": "",
    "pinned": False,
}


def test_a_long_valid_list_validates_whole() -> None:
    """Fails when a list a write stores, or a snapshot carries, is refused for its
    length: the server builds these models itself from stored rows and extracted facts.
    A list of a route's declared body validates whole as well: at its maximum where it
    states one, at any length where it states none."""
    words = [f"t{index}" for index in range(5000)]
    written = MemorySetInput.model_validate(
        {**IDENT, "memory_key": "k", "value": "v", "tags": words, "entities": words}
    )
    assert written.tags == words
    assert written.entities == words
    some = words[:2000]
    entry = _BulkSetEntry.model_validate(
        {
            "memory_key": "k",
            "value": "v",
            "entities": some,
            "files": some,
            "concepts": some,
            "relations": [[word, "uses", word] for word in some],
            "derived": [{"fact": word} for word in some],
        }
    )
    assert (entry.entities, entry.files, entry.concepts) == (some, some, some)
    assert entry.relations == [(word, "uses", word) for word in some]
    assert entry.derived == [{"fact": word} for word in some]
    snapshot = NamespaceSnapshotOutput.model_validate(
        {**_SNAPSHOT, "memories": [{**_ROW, "tags": words}]}
    )
    assert snapshot.memories[0].tags == words
    most = words[:MINT_NAMESPACES_MAX]
    minted = admin_models.TokenMintInput.model_validate({"org": "o", "namespaces": most})
    assert minted.namespaces == most
    bot = account_routes.BotInput.model_validate({**_BOT, "namespace_roles": words})
    assert bot.namespace_roles == words


_MINT_OVER = [f"n{index}" for index in range(MINT_NAMESPACES_MAX + 1)]


@pytest.mark.parametrize(
    ("name", "over"),
    [
        ("namespaces", _MINT_OVER),
        ("ns_roles", dict.fromkeys(_MINT_OVER, "viewer")),
        ("roles", [*GRANT_ROLES, "viewer"]),
    ],
    ids=["namespaces", "ns_roles", "roles"],
)
def test_the_mint_body_states_a_maximum_for_each_collection(name: str, over: Any) -> None:
    """Fails when a list or the object of the `token.mint` body validates one entry over
    its maximum, or answers more than the one `too_long` error at its own field. Each
    stops at its first invalid item as well, so the walk counts one error for it."""
    body = {"org": "o", "namespaces": ["n"], name: over}
    errors = _errors_of(admin_models.TokenMintInput, body)
    assert [(error["type"], error["loc"]) for error in errors] == [("too_long", (name,))]
    assert _declared(admin_models.TokenMintInput, name) == (1, [""])


def test_a_list_that_states_a_maximum_checks_its_length_before_its_items(
    served: dict[str, Any],
) -> None:
    """Fails when a list that states a maximum validates an item before its length (one
    over the maximum answers `too_long` alone), or stops at its first invalid item (at
    the maximum every invalid item is counted)."""
    op = served["ops"]["memory.touch"]
    for answer in _answers(served["wired"], op, {**IDENT, "memory_keys": list(range(1001))}):
        assert [(error["type"], error["loc"]) for error in answer["errors"]] == [
            ("too_long", ["memory_keys"])
        ]
        assert "errors_more" not in answer
    for answer in _answers(served["wired"], op, {**IDENT, "memory_keys": list(range(1000))}):
        assert len(answer["errors"]) == ERRORS_LISTED
        assert answer["errors_more"] == 1000 - ERRORS_LISTED
    assert served["ran"] == []
