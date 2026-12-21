"""The deployment itself, outside the op registry: health, background
workers, the model and provider settings, and releasing a self-signup claim
— the dashboard's Admin views. Most need a platform or org admin token.
(The admin *operations*, like `admin.users`, are on `agent.client.admin`.)

status = await agent.deployment.workers_status()
models = await agent.deployment.models()  # then validate_models / save_models
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from loom.admin_routes import AdminRoutes

if TYPE_CHECKING:
    from loom.agent import Agent


class DeploymentClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent
        # Every /v1/admin/* route, one method each (generated); these methods are the
        # curated layer over them.
        self.routes: AdminRoutes = AdminRoutes(agent)

    async def _call(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self._agent.transport.request_json(method, path, json=body)

    async def health(self, *, include: str | Sequence[str] | None = None) -> dict[str, Any]:
        """What /v1/health reports: the store, the workers, problems and their fixes.
        `include` adds the blocks it names, each reported on its own: `workers`,
        `langfuse`, `events`, `embedding_cache`, `llm_cache`, `otel`, `mirrors`,
        `postgres`, `capacity`. It takes a list, or the route's own comma-joined text;
        the route ignores a name it does not know."""
        blocks = include if isinstance(include, str) else ",".join(include or ())
        return await self._agent.transport.request_json(
            "GET", "/v1/health", params={"include": blocks} if blocks else None
        )

    async def workers_status(self) -> dict[str, Any]:
        """Each background worker: its state, interval, last pass and what it counted,
        why it is off."""
        return await self._call("GET", "/v1/admin/workers.status")

    async def settings(self, prefix: str = "", changed: bool = False) -> dict[str, Any]:
        """Every setting: value in force, default, where the value came from
        (override, dashboard, env, env_file, settings_file, inferred, default) and
        whether it is live. `changed`: only the ones off their default or overridden.
        The answer's `clickhouse` holds the oldest replica's version against Loom's floor."""
        return await self._call(
            "POST", "/v1/admin/settings.list", {"prefix": prefix, "changed": changed}
        )

    async def set_setting(self, name: str, value: Any, *, expected: Any = ...) -> dict[str, Any]:
        """Override a live setting for the whole deployment; outlives a restart.
        `expected`: change nothing (409) unless that is the value in force. The answer's
        `warnings` say what the stored value means for sources already there."""
        body: dict[str, Any] = {"name": name, "value": value}
        if expected is not ...:
            body["expected"] = expected
        return await self._call("POST", "/v1/admin/settings.set", body)

    async def reset_setting(self, name: str, *, expected: Any = ...) -> dict[str, Any]:
        """Remove the override: back to the environment's value or the default.
        `expected`: change nothing (409) unless that is the value in force. The answer's
        `warnings` say what the value now in force means for sources already there."""
        body: dict[str, Any] = {"name": name, "clear": True}
        if expected is not ...:
            body["expected"] = expected
        return await self._call("POST", "/v1/admin/settings.set", body)

    async def setting_history(self, name: str = "", limit: int = 50) -> dict[str, Any]:
        """Recorded changes of one setting ("" = all), newest first."""
        return await self._call(
            "POST", "/v1/admin/settings.history", {"name": name, "limit": limit}
        )

    async def models(self) -> dict[str, Any]:
        """The LLM and embedding settings in force, and any change pending."""
        return await self._call("GET", "/v1/admin/models")

    async def validate_models(self, setup: dict[str, Any]) -> dict[str, Any]:
        """Check a model setup (the `models()` shape: llm, embedding, keys,
        expected_version) against the providers before saving it."""
        return await self._call("POST", "/v1/admin/models/validate", setup)

    async def save_models(self, setup: dict[str, Any]) -> dict[str, Any]:
        return await self._call("POST", "/v1/admin/models", setup)

    async def reset_models(self, expected_version: str) -> dict[str, Any]:
        """Back to the settings the environment gives."""
        return await self._call(
            "POST", "/v1/admin/models/reset", {"expected_version": expected_version}
        )

    async def retry_models(self, config_id: str) -> dict[str, Any]:
        return await self._call("POST", "/v1/admin/models/retry", {"config_id": config_id})

    async def discard_models(self, config_id: str) -> dict[str, Any]:
        """Give up a failed model change that never replaced a live table."""
        return await self._call("POST", "/v1/admin/models/discard", {"config_id": config_id})

    async def release_claim(self, org: str, namespace: str, reason: str) -> dict[str, Any]:
        """Release a self-signup claim: revoke its grants, clear the owner, deactivate it."""
        return await self._call(
            "POST",
            "/v1/admin/claim_release",
            {"org": org, "namespace": namespace, "reason": reason},
        )
