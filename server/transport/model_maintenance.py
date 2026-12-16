"""Keep the model control plane reachable while data-plane work is draining,
refuse work on a process whose configuration drifted from the deployment's, and
refuse everything but the health probes on a cell its own rows do not let serve, or
on a process its deployment's cell state gates."""

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from server.core import cell, deployment_config, retirement
from server.core.errors import classified
from server.core.model_work_gate import ModelChangeInProgress, ModelWorkGate, get_model_work_gate
from server.settings import settings

# The probes a load balancer or orchestrator reads: every gate here lets them through.
_HEALTH_PATHS = ("/v1/health", "/v1/health/live", "/v1/health/ready", "/v1/health/deployment")


def _control_request(scope: Scope) -> bool:
    path = scope.get("path", "").rstrip("/")
    if path in _HEALTH_PATHS or path in ("/v1/whoami", "/v1/auth/login", "/v1/admin/models"):
        return True
    # The JWKS too: a gateway verifying the identity token of the model calls a
    # model change makes reads it there.
    if path.startswith(("/v1/admin/models/", "/oauth/", "/.well-known/", "/v1/.well-known/")):
        return True
    # Dashboard page and asset loads: any GET outside the API and MCP roots.
    return scope.get("method") in ("GET", "HEAD") and not (
        path in ("/v1", "/mcp") or path.startswith(("/v1/", "/mcp/"))
    )


def _probe_or_page(scope: Scope) -> bool:
    path = scope.get("path", "").rstrip("/")
    if path in _HEALTH_PATHS:
        return True
    return scope.get("method") in ("GET", "HEAD") and not (
        path in ("/v1", "/mcp", "/oauth") or path.startswith(("/v1/", "/mcp/", "/oauth/"))
    )


def _health_probe(scope: Scope) -> bool:
    return scope.get("path", "").rstrip("/") in _HEALTH_PATHS


def _record_refusal(scope: Scope, code: str) -> None:
    """One tick of `loom.process.refusals`. `op` for a request whose verified twin writes
    a counted ledger row: a POST naming a registered op, the assistant's answers, and every
    MCP POST (its body is not read here, so a refused initialize counts too)."""
    from server.observability.metrics import record_process_refusal
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.tenancy_gate import ASSISTANT_PATH

    path = scope.get("path", "").rstrip("/")
    transport = "other"
    if scope["type"] == "http" and (path == "/mcp" or path.startswith("/mcp/")):
        transport = "mcp"
    elif scope["type"] == "http" and path.startswith("/v1/"):
        transport = "http"
    post = scope["type"] == "http" and scope.get("method") == "POST"
    op = path.startswith("/v1/") and path.removeprefix("/v1/") in OPERATIONS_BY_NAME
    surface = "op" if post and (op or path in (ASSISTANT_PATH, "/mcp")) else "other"
    record_process_refusal(code, transport=transport, surface=surface)


async def _close(scope: Scope, send: Send, code: str) -> None:
    """A websocket close 1013, counted as a refusal."""
    _record_refusal(scope, code)
    await send({"type": "websocket.close", "code": 1013})


async def _refuse(
    scope: Scope, receive: Receive, send: Send, *, code: str, message: str, retry_after: str
) -> None:
    """A 503 that also closes the connection, or a websocket close 1013."""
    if scope["type"] == "websocket":
        await _close(scope, send, code)
        return
    response = _unavailable(
        scope,
        code=code,
        message=message,
        headers={"Retry-After": retry_after, "Cache-Control": "no-store", "Connection": "close"},
    )
    await response(scope, receive, send)


async def _refuse_cell(scope: Scope, receive: Receive, send: Send, reason: str) -> None:
    """A cell whose own rows are unread, absent, or do not accept this process's
    configuration serves nothing but its health probes: no sign-in, mint, refresh,
    SCIM call or page, so nothing reaches it that its directory did not accept. A
    process with LOOM_CELL unset on a deployment whose cell state gates it answers
    the same way: another process behind the same address may serve the call."""
    if settings.cell:
        message = f"This server cannot serve as its cell yet: {reason}. Retry shortly."
    else:
        message = f"This server serves nothing now: {reason}."
    await _refuse(scope, receive, send, code="AUTH_UNAVAILABLE", message=message, retry_after="5")


def _unavailable(scope: Scope, *, code: str, message: str, headers: dict[str, str]) -> JSONResponse:
    """A 503 in the envelope every other error has (this middleware runs outside
    the exception handlers), counted in `loom.process.refusals`."""
    _record_refusal(scope, code)
    detail = classified({"code": code, "message": message}, 503)
    return JSONResponse({"detail": detail}, status_code=503, headers=headers)


async def _refuse_drifted(scope: Scope, receive: Receive, send: Send) -> None:
    """Not-ready stops new connections only. A drifted process would keep
    serving the open ones in another embedding space or under another root
    secret, so it answers 503 and closes each until it is replaced."""
    message = (
        "This server's configuration differs from the deployment's. Retry: another server answers."
    )
    await _refuse(scope, receive, send, code="CONFIG_DRIFT", message=message, retry_after="1")


async def _refuse_refused_configuration(scope: Scope, receive: Receive, send: Send) -> None:
    """Held for a configuration the gateway check refused: nothing is
    rebuilding and only an operator ends it, so no Retry-After, and a code
    the SDKs never retry. The reason is in /v1/health, for the operator."""
    response = _unavailable(
        scope,
        code="GATEWAY_REQUIRED",
        message="This server refuses model work: the model configuration saved in "
        "the dashboard sends model calls off the inference gateway "
        "(/v1/health: model_configuration_refused). Save one at a host in "
        "LOOM_INFERENCE_GATEWAY_HOSTS, or reset it to the environment's.",
        headers={"Cache-Control": "no-store"},
    )
    await response(scope, receive, send)


class ModelMaintenanceMiddleware:
    def __init__(self, app: ASGIApp, gate: ModelWorkGate | None = None) -> None:
        self.app = app
        self.gate = gate or get_model_work_gate()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        try:
            async with retirement.get_gate().admit():
                await self._dispatch(scope, receive, send)
        except retirement.ProcessStopping:
            await _refuse(
                scope,
                receive,
                send,
                code="PROCESS_STOPPING",
                message="This server is stopping. Retry another server.",
                retry_after="1",
            )

    async def _dispatch(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (reason := cell.gate_reason()) and not _health_probe(scope):
            await _refuse_cell(scope, receive, send, reason)
            return
        if deployment_config.drift() and not _probe_or_page(scope):
            await _refuse_drifted(scope, receive, send)
            return
        if _control_request(scope):
            await self.app(scope, receive, send)
            return
        try:
            async with self.gate.admit():
                # Keep admission through response/background-task completion,
                # not just until a streaming response's headers are available.
                await self.app(scope, receive, send)
        except ModelChangeInProgress:
            if scope["type"] == "websocket":
                held = "GATEWAY_REQUIRED" if self.gate.refusal else "MODEL_CHANGE_IN_PROGRESS"
                await _close(scope, send, held)
                return
            if self.gate.refusal:
                await _refuse_refused_configuration(scope, receive, send)
                return
            response = _unavailable(
                scope,
                code="MODEL_CHANGE_IN_PROGRESS",
                message="Embedding configuration is being rebuilt. Retry when setup is complete.",
                headers={"Retry-After": "3", "Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
