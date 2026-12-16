"""Meter each real request while keeping provider credentials in the controller."""

from __future__ import annotations

import json
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from examples.software_factory.factory.model import TRANSPORT_TIMEOUT_S

from .spending import Spending

ATTRIBUTION_HEADERS = {
    "x-factory-org": "org",
    "x-factory-namespace": "namespace",
    "x-factory-feature": "feature",
    "x-factory-order": "order",
}
RATE_LIMIT_HEADERS = {
    "retry-after": "upstream_retry_after_s",
    "anthropic-ratelimit-input-tokens-limit": "upstream_input_tokens_limit",
    "anthropic-ratelimit-input-tokens-remaining": "upstream_input_tokens_remaining",
}
RATE_LIMIT_CODES = frozenset({"enforced_spend_limit_reached", "ramp_limit_exceeded"})


def _rate_limit_details(response: httpx.Response) -> dict[str, str | int]:
    details: dict[str, str | int] = {}
    for header, key in RATE_LIMIT_HEADERS.items():
        value = response.headers.get(header, "")
        if re.fullmatch(r"[0-9]{1,12}", value):
            details[key] = int(value)
    try:
        payload = response.json()
    except ValueError:
        return details
    error = payload.get("error") if isinstance(payload, dict) else None
    attributes = error.get("details") if isinstance(error, dict) else None
    code = attributes.get("error_code") if isinstance(attributes, dict) else None
    if isinstance(code, str) and code in RATE_LIMIT_CODES:
        details["upstream_limit_code"] = code
    return details


def decode(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON field")
            result[key] = value
        return result

    def constant(_):
        raise ValueError("Nonfinite JSON number")

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)


def cache_control(value):
    if value is not None and (
        not isinstance(value, dict)
        or set(value) - {"type", "ttl"}
        or value.get("type") != "ephemeral"
        or value.get("ttl") not in {None, "5m", "1h"}
    ):
        raise ValueError("Unknown prompt-cache pricing category")


def text_request(payload):
    """The byte reservation covers text and custom tools, without paid side services."""
    if (
        not isinstance(payload, dict)
        or payload.get("service_tier") not in {None, "standard"}
        or payload.get("inference_geo") not in {None, "global"}
    ):
        raise ValueError("Request uses an unfrozen provider price category")
    cache_control(payload.get("cache_control"))
    blocks = []
    system = payload.get("system")
    if isinstance(system, list):
        blocks.extend(system)
    for message in payload.get("messages", []):
        content = message.get("content")
        if isinstance(content, list):
            blocks.extend(content)
    for tool in payload.get("tools", []):
        if tool.get("type") not in {None, "custom"}:
            raise ValueError("Hosted tools have no frozen price")
        cache_control(tool.get("cache_control"))
    while blocks:
        block = blocks.pop()
        if not isinstance(block, dict) or block.get("type") not in {
            "text",
            "tool_use",
            "tool_result",
            "thinking",
            "redacted_thinking",
        }:
            raise ValueError("Only text blocks have a reserved input bound")
        cache_control(block.get("cache_control"))
        if block["type"] == "tool_result" and isinstance(block.get("content"), list):
            blocks.extend(block["content"])


class Gateway:
    def __init__(self, spending: Spending, api_key: str, token: str, *, transport=None):
        if (
            not isinstance(api_key, str)
            or not api_key
            or not isinstance(token, str)
            or not token
            or api_key == token
        ):
            raise ValueError("Distinct upstream and private gateway credentials are required")
        self.spending, self.token = spending, token
        self.credentials = (api_key, token)
        self.client = httpx.Client(
            base_url="https://api.anthropic.com",
            headers={"x-api-key": api_key},
            timeout=httpx.Timeout(TRANSPORT_TIMEOUT_S, connect=5),
            transport=transport if transport is not None else httpx.HTTPTransport(retries=0),
            follow_redirects=False,
        )
        self.server = self.thread = None
        self.closed = False

    def contains_credential(self, value):
        if isinstance(value, str):
            return any(secret in value for secret in self.credentials)
        if isinstance(value, dict):
            return any(
                self.contains_credential(key) or self.contains_credential(item)
                for key, item in value.items()
            )
        if isinstance(value, list):
            return any(self.contains_credential(item) for item in value)
        return False

    def authorize(self, headers):
        value = headers.get("x-api-key", "")
        if not isinstance(value, str) or not secrets.compare_digest(value, self.token):
            raise PermissionError("Gateway credential refused")
        if headers.get("anthropic-version") != "2023-06-01":
            raise ValueError("Freeze the Messages API version")
        if self.closed:
            raise PermissionError("Gateway is closed")

    def forward(self, payload, headers, *, raw_body=None):
        headers = {key.lower(): value for key, value in headers.items()}
        self.authorize(headers)
        if raw_body is None:
            raw_body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        else:
            parsed = decode(raw_body)
            if payload is not None and parsed != payload:
                raise ValueError("Request bytes differ from the parsed payload")
            payload = parsed
        role = headers.get("x-factory-role", "loom")
        text_request(payload)
        attribution = {
            field: headers[header]
            for header, field in ATTRIBUTION_HEADERS.items()
            if header in headers
        }
        if self.contains_credential(attribution) or self.contains_credential(
            headers.get("anthropic-beta")
        ):
            raise ValueError("Credentials cannot be used as attribution or feature flags")
        ticket = self.spending.reserve(
            payload, role=role, attribution=attribution, raw_input_bytes=len(raw_body)
        )
        try:
            forwarded = {"anthropic-version": "2023-06-01", "content-type": "application/json"}
            if headers.get("anthropic-beta"):
                forwarded["anthropic-beta"] = headers["anthropic-beta"]
            response = self.client.post("/v1/messages", content=raw_body, headers=forwarded)
            response.raise_for_status()
            body = response.json()
            identifier = response.headers.get("request-id", "")
            if self.contains_credential(body) or self.contains_credential(identifier):
                raise ValueError("Provider response echoed a private credential")
            self.spending.settle(ticket, body, identifier)
            return response
        except httpx.HTTPStatusError as error:
            self._settle_error_status(ticket, error)
            raise
        except BaseException as error:  # Cancellation also leaves a potentially billed dispatch.
            self._unknown(ticket, error)
            raise

    def _settle_error_status(self, ticket, error):
        """An HTTP error status carries no usage, so nothing was billed: it settles at
        $0 and the gateway stays open for Loom's retry. Any other status may have been
        billed and keeps the reservation unknown."""
        status = error.response.status_code
        if not 400 <= status <= 599:
            self._unknown(ticket, error)
            return
        identifier = error.response.headers.get("request-id", "")
        if self.contains_credential(identifier):
            identifier = ""
        try:
            self.spending.failed(ticket, status, identifier)
        except (OSError, ValueError):
            pass  # The journal write failed, which poisons and blocks it.

    def _unknown(self, ticket, error):
        try:
            self.spending.unknown(ticket, type(error).__name__)
        except (OSError, ValueError):
            pass

    def start(self, *, host="0.0.0.0", port=0):
        if self.closed or self.server is not None:
            raise RuntimeError("Start a gateway exactly once")
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                try:
                    headers = {key.lower(): value for key, value in self.headers.items()}
                    if any(
                        len(self.headers.get_all(name, [])) > 1
                        for name in (
                            "Content-Length",
                            "X-Api-Key",
                            "X-Factory-Role",
                            "Anthropic-Version",
                        )
                    ):
                        raise ValueError("Ambiguous gateway headers")
                    gateway.authorize(headers)
                    size = int(self.headers.get("Content-Length", "0"))
                    if (
                        self.path != "/v1/messages"
                        or not 0 < size <= 8 * 1024 * 1024
                        or self.headers.get("Transfer-Encoding")
                    ):
                        raise ValueError("Unsupported gateway request")
                    self.connection.settimeout(5)
                    raw = self.rfile.read(size)
                    if len(raw) != size:
                        raise ValueError("Incomplete gateway request")
                    response = gateway.forward(None, headers, raw_body=raw)
                    body = response.content
                    self.send_response(response.status_code)
                    self.send_header("Content-Type", "application/json")
                    if response.headers.get("request-id"):
                        self.send_header("request-id", response.headers["request-id"])
                except Exception as error:  # noqa: BLE001 — errors must not expose prompts, provider payloads or credentials
                    self.send_response(503)
                    details: dict[str, str | int] = {"type": type(error).__name__}
                    if isinstance(error, httpx.HTTPStatusError):
                        details["upstream_status"] = error.response.status_code
                        if error.response.status_code == 429:
                            details.update(_rate_limit_details(error.response))
                        identifier = error.response.headers.get("request-id", "")
                        if re.fullmatch(
                            r"[A-Za-z0-9_.-]{1,128}", identifier
                        ) and not gateway.contains_credential(identifier):
                            self.send_header("request-id", identifier)
                    body = json.dumps({"error": details}).encode()
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # The provider receipt or unsettled reservation is already durable.

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self.server.server_address[1]

    def close(self):
        self.closed = True
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
            self.server = None
        self.client.close()
