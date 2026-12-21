"""A rate-limited upstream for budget tests: a Starlette app under uvicorn in a process of
its own, on a free port.

    with UpstreamFake() as upstream:
        upstream.configure(UpstreamPlan(rps=10, retry_after_s=2, headers="ietf"))
        httpx.get(f"{upstream.url}/call", headers={"X-Test-Principal": "live:a"})
        assert max(per_window(upstream.arrivals())) <= 610

`GET /call` answers 200 while its token bucket holds a token and 429 past it, with
`Retry-After` when the plan sets one; `throttle_next` makes the next call a 429 whatever the
bucket holds. Every answer carries the plan's rate-limit headers, and every call is logged
on the fake's monotonic clock.
"""

from __future__ import annotations

import multiprocessing as mp
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal

import httpx

from tests.integration._ports import free_port


@dataclass
class UpstreamPlan:
    rps: float  # the token bucket's rate; over it the answer is 429
    burst: float = 1.0
    retry_after_s: int | None = None  # sent on a 429
    headers: Literal["none", "ietf", "x"] = "none"  # RateLimit-* or X-RateLimit-* on every answer


@dataclass(frozen=True)
class Arrival:
    t: float  # the fake's monotonic clock
    principal: str  # X-Test-Principal
    method_class: str  # X-Test-Class
    status: int


def per_window(arrivals: Sequence[Arrival], window_s: float = 60.0) -> list[int]:
    """The calls in each window of `window_s` from the first arrival, 429s included."""
    if not arrivals:
        return []
    start = min(a.t for a in arrivals)
    counts: dict[int, int] = {}
    for a in arrivals:
        i = int((a.t - start) // window_s)
        counts[i] = counts.get(i, 0) + 1
    return [counts.get(i, 0) for i in range(max(counts) + 1)]


class _Bucket:
    def __init__(self, plan: UpstreamPlan) -> None:
        self.plan = plan
        self.tokens = plan.burst
        self.at = time.monotonic()
        self.throttle: int | None = None

    def take(self) -> tuple[int, dict[str, str]]:
        now = time.monotonic()
        plan = self.plan
        self.tokens = min(plan.burst, self.tokens + (now - self.at) * plan.rps)
        self.at = now
        headers: dict[str, str] = {}
        if self.throttle is not None:
            status, headers["Retry-After"] = 429, str(self.throttle)
            self.throttle = None
        elif self.tokens >= 1:
            status, self.tokens = 200, self.tokens - 1
        else:
            status = 429
            if plan.retry_after_s is not None:
                headers["Retry-After"] = str(plan.retry_after_s)
        remaining = int(self.tokens)
        reset = max(0.0, (1 - self.tokens) / plan.rps) if remaining == 0 else 0.0
        if plan.headers == "ietf":
            headers["RateLimit-Policy"] = f'"default";q={plan.rps:g};w=1'
            headers["RateLimit"] = f'"default";r={remaining};t={reset:.3f}'
        elif plan.headers == "x":
            headers["X-RateLimit-Limit"] = f"{plan.rps:g}"
            headers["X-RateLimit-Remaining"] = str(remaining)
            headers["X-RateLimit-Reset"] = f"{reset:.3f}"
        return status, headers


def _serve(port: int) -> None:
    import uvicorn
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    bucket = _Bucket(UpstreamPlan(rps=1000.0, burst=1000.0))
    arrivals: list[dict[str, Any]] = []

    async def call(request: Request) -> Response:
        status, headers = bucket.take()
        arrivals.append(
            {
                "t": time.monotonic(),
                "principal": request.headers.get("x-test-principal", ""),
                "method_class": request.headers.get("x-test-class", ""),
                "status": status,
            }
        )
        return JSONResponse({"status": status}, status_code=status, headers=headers)

    async def configure(request: Request) -> Response:
        nonlocal bucket
        bucket = _Bucket(UpstreamPlan(**await request.json()))
        return JSONResponse({})

    async def throttle(request: Request) -> Response:
        bucket.throttle = int((await request.json())["retry_after_s"])
        return JSONResponse({})

    async def listed(request: Request) -> Response:
        return JSONResponse(arrivals)

    app = Starlette(
        routes=[
            Route("/call", call),
            Route("/_config", configure, methods=["POST"]),
            Route("/_throttle", throttle, methods=["POST"]),
            Route("/_arrivals", listed),
        ]
    )
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


class UpstreamFake:
    """The fake upstream's process, from `with` to its end."""

    def __init__(self) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._process = mp.get_context("spawn").Process(
            target=_serve, args=(self.port,), daemon=True
        )

    def __enter__(self) -> UpstreamFake:
        self._process.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                httpx.get(f"{self.url}/_arrivals", timeout=1).raise_for_status()
                return self
            except httpx.HTTPError:
                time.sleep(0.1)
        self._process.kill()
        raise RuntimeError("the fake upstream did not answer in 30 s")

    def __exit__(self, *exc: object) -> None:
        self._process.terminate()
        self._process.join(10)

    def configure(self, plan: UpstreamPlan) -> None:
        httpx.post(f"{self.url}/_config", json=asdict(plan)).raise_for_status()

    def throttle_next(self, retry_after_s: int) -> None:
        """The next /call answers 429 with this Retry-After, whatever the bucket holds."""
        httpx.post(
            f"{self.url}/_throttle", json={"retry_after_s": retry_after_s}
        ).raise_for_status()

    def arrivals(self) -> list[Arrival]:
        got = httpx.get(f"{self.url}/_arrivals")
        got.raise_for_status()
        return [Arrival(**a) for a in got.json()]
