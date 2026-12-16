"""A provider dispatch is reserved durably and never retried with unknown cost."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from examples.software_factory.harbor.gateway import Gateway
from examples.software_factory.harbor.spending import Spending


class SpendingContracts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "spending.jsonl"
        self.journal = Spending(self.path, dollars="1", model="claude-haiku-5-5")
        self.addCleanup(self.journal.close)
        self.payload = {
            "model": "claude-haiku-5-5",
            "max_tokens": 1000,
            "messages": [{"role": "user", "content": "Fix the issue."}],
        }
        self.headers = {
            "x-api-key": "private-gate",
            "anthropic-version": "2023-06-01",
            "x-factory-role": "solver",
        }

    def response(self, *, model="claude-haiku-5-5", **usage):
        return {
            "model": model,
            "usage": {
                "input_tokens": 100,
                "output_tokens": 20,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                **usage,
            },
            "content": [],
        }

    def gateway(self, handler):
        gateway = Gateway(
            self.journal, "UPSTREAM_SECRET", "private-gate", transport=httpx.MockTransport(handler)
        )
        self.addCleanup(gateway.close)
        return gateway

    def test_reservation_is_flushed_before_upstream_and_usage_is_priced(self):
        calls = []

        def provider(request):
            rows = [json.loads(line) for line in self.path.read_text().splitlines()]
            self.assertEqual(rows[-1]["event"], "reserved")
            self.assertEqual(request.headers["x-api-key"], "UPSTREAM_SECRET")
            calls.append(request)
            return httpx.Response(
                200,
                headers={"request-id": "actual-request"},
                json={
                    "model": "claude-haiku-5-5",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                    },
                    "content": [],
                },
            )

        result = self.gateway(provider).forward(self.payload, self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertEqual(str(self.journal.spent), "0.00002")
        self.assertEqual(self.journal.pending, {})
        self.assertNotIn("UPSTREAM_SECRET", self.path.read_text())
        self.assertNotIn("private-gate", self.path.read_text())
        self.assertNotIn("Fix the issue", self.path.read_text())

    def test_unlimited_run_keeps_costs_and_reopens_without_a_spend_ceiling(self):
        path = self.path.with_name("uncapped.jsonl")
        journal = Spending(path, dollars=None, model="claude-haiku-5-5")
        self.addCleanup(journal.close)
        for index in range(20):
            ticket = journal.reserve({**self.payload, "max_tokens": 128000}, role="solver")
            journal.settle(ticket, self.response(output_tokens=128000), f"uncapped-{index}")
        summary = journal.summary()
        self.assertGreater(summary["spent_usd"], 1)
        self.assertIsNone(summary["limit_usd"])
        self.assertIsNone(summary["remaining_usd"])
        self.assertTrue(summary["complete"])
        journal.close()
        restored = Spending(path, dollars=None, model="claude-haiku-5-5")
        self.addCleanup(restored.close)
        self.assertEqual(restored.summary(), summary)

    def test_native_payload_preserves_cache_and_prices_the_actual_usage(self):
        payload = {
            **self.payload,
            "system": [
                {"type": "text", "text": "Project context", "cache_control": {"type": "ephemeral"}}
            ],
        }
        self.assertIn("cache_control", payload["system"][0])
        payload["system"][0]["cache_control"]["ttl"] = "1h"
        seen = []
        response = self.response(
            cache_read_input_tokens=1000,
            cache_creation_input_tokens=200,
            cache_creation={"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 100},
        )

        def provider(request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, headers={"request-id": "native-cache"}, json=response)

        result = self.gateway(provider).forward(payload, {**self.headers, "x-factory-role": "loom"})
        self.assertEqual(seen, [payload])
        self.assertEqual(result.json(), response)
        self.assertAlmostEqual(float(self.journal.spent), 0.0000625)
        self.assertEqual(self.journal.summary()["input_tokens"], 1300)
        self.journal.close()
        restored = Spending(self.path, dollars="1", model="claude-haiku-5-5")
        self.addCleanup(restored.close)
        self.assertEqual(restored.spent, self.journal.spent)

    def test_cached_prompt_selects_the_long_context_rate(self):
        payload = {**self.payload, "messages": [{"role": "user", "content": "x" * 110000}]}
        ticket = self.journal.reserve(payload, role="loom")
        self.journal.settle(
            ticket, self.response(input_tokens=1, cache_read_input_tokens=100000), "long-cache"
        )
        self.assertAlmostEqual(float(self.journal.spent), 0.0050505)

    def test_solver_and_native_models_use_their_own_frozen_rates(self):
        path = self.path.with_name("mixed-models.jsonl")
        journal = Spending(
            path, dollars=None, model="claude-sonnet-5-5", native_model="claude-haiku-5-5"
        )
        self.addCleanup(journal.close)
        for role, model in (
            ("solver", "claude-sonnet-5-5"),
            ("judge", "claude-sonnet-5-5"),
            ("loom", "claude-haiku-5-5"),
        ):
            ticket = journal.reserve({**self.payload, "model": model}, role=role)
            journal.settle(ticket, self.response(model=model), "request-" + role)
        costs = journal.summary()["by_role"]
        self.assertAlmostEqual(costs["solver"]["spent_usd"], 0.0004)
        self.assertAlmostEqual(costs["judge"]["spent_usd"], 0.0004)
        self.assertAlmostEqual(costs["loom"]["spent_usd"], 0.00002)
        self.assertEqual(
            journal.rates("claude-sonnet-5-5", 100001), journal.rates("claude-sonnet-5-5", 0)
        )
        journal.close()
        restored = Spending(
            path, dollars=None, model="claude-sonnet-5-5", native_model="claude-haiku-5-5"
        )
        self.addCleanup(restored.close)
        self.assertEqual(restored.summary(), journal.summary())

    def test_opus_and_sonnet_use_published_cache_hit_prices(self):
        for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
            journal = Spending(self.path.with_name(model + ".jsonl"), dollars=None, model=model)
            self.addCleanup(journal.close)
            usage = {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_input_tokens": 1000000,
                "cache_creation_input_tokens": 0,
                "cache_creation": {},
            }
            _, _, cost = journal.usage_cost(model, usage)
            self.assertEqual(float(cost), 0.2 if model == "claude-opus-5-5" else 0.1)

    def test_failed_dispatch_retains_reservation_and_blocks_the_next(self):
        calls = []

        def provider(request):
            calls.append(request)
            raise httpx.ReadTimeout("response lost", request=request)

        gateway = self.gateway(provider)
        with self.assertRaises(httpx.ReadTimeout):
            gateway.forward(self.payload, self.headers)
        with self.assertRaises(PermissionError):
            gateway.forward(self.payload, self.headers)
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.journal.pending)
        self.assertTrue(self.journal.blocked)

    def test_wrong_credentials_or_model_never_dispatch(self):
        def provider(_):
            self.fail("A refused request reached the paid provider")

        gateway = self.gateway(provider)
        with self.assertRaises(PermissionError):
            gateway.forward(self.payload, {**self.headers, "x-api-key": "wrong"})
        with self.assertRaises(PermissionError):
            gateway.forward({**self.payload, "model": "other-model"}, self.headers)
        self.assertFalse(any(row["event"] == "reserved" for row in self.journal.rows))

    def test_gateway_reports_upstream_failure_metadata_without_settling_usage(self):
        gateway = self.gateway(
            lambda _: httpx.Response(
                429,
                headers={
                    "request-id": "provider-failure",
                    "retry-after": "12",
                    "anthropic-ratelimit-input-tokens-limit": "100000",
                    "anthropic-ratelimit-input-tokens-remaining": "0",
                },
                json={
                    "error": {
                        "message": "private upstream detail",
                        "details": {"error_code": "ramp_limit_exceeded"},
                    }
                },
            )
        )
        port = gateway.start(host="127.0.0.1")
        with httpx.Client(trust_env=False) as client:
            response = client.post(
                f"http://127.0.0.1:{port}/v1/messages", json=self.payload, headers=self.headers
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["request-id"], "provider-failure")
        self.assertEqual(
            response.json(),
            {
                "error": {
                    "type": "HTTPStatusError",
                    "upstream_status": 429,
                    "upstream_retry_after_s": 12,
                    "upstream_input_tokens_limit": 100000,
                    "upstream_input_tokens_remaining": 0,
                    "upstream_limit_code": "ramp_limit_exceeded",
                }
            },
        )
        # An error status carries no usage: settled at $0, and the gateway stays open.
        self.assertFalse(self.journal.blocked)
        self.assertEqual(self.journal.rows[-1]["event"], "failed")
        self.assertEqual(self.journal.rows[-1]["request_id"], "provider-failure")

    def test_upstream_error_status_settles_unbilled(self):
        gateway = self.gateway(lambda _: httpx.Response(529, json={"error": "overloaded"}))
        with self.assertRaises(httpx.HTTPStatusError):
            gateway.forward(self.payload, self.headers)
        self.assertFalse(self.journal.blocked)
        self.assertFalse(self.journal.pending)
        summary = self.journal.summary()
        self.assertEqual((summary["failed_requests"], summary["spent_usd"]), (1, 0.0))

    def test_failed_receipt_survives_restart(self):
        gateway = self.gateway(lambda _: httpx.Response(529, json={"error": "overloaded"}))
        with self.assertRaises(httpx.HTTPStatusError):
            gateway.forward(self.payload, self.headers)
        self.journal.close()
        restored = Spending(self.path, dollars="1", model="claude-haiku-5-5")
        self.assertFalse(restored.blocked)
        self.assertFalse(restored.pending)
        self.assertEqual(restored.summary()["failed_requests"], 1)
        restored.close()

    def test_concurrent_requests_cannot_reserve_more_than_the_allowance(self):
        self.journal.reserve({**self.payload, "max_tokens": 128000}, role="solver")
        self.journal.reserve({**self.payload, "max_tokens": 128000}, role="solver")
        self.journal.reserve({**self.payload, "max_tokens": 128000}, role="judge")
        with self.assertRaises(PermissionError):
            self.journal.reserve({**self.payload, "max_tokens": 128000}, role="solver")

    def test_missing_cache_counters_remain_unknown(self):
        for index, usage in enumerate(
            ({}, {"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 5})
        ):
            with self.subTest(usage=usage):
                meter = Spending(
                    self.path.with_name(f"case-{index}.jsonl"),
                    dollars="1",
                    model="claude-haiku-5-5",
                )
                gateway = Gateway(
                    meter,
                    "UPSTREAM_SECRET",
                    "private-gate",
                    transport=httpx.MockTransport(
                        lambda _, usage=usage: httpx.Response(
                            200,
                            headers={"request-id": "request"},
                            json={"model": "claude-haiku-5-5", "usage": usage},
                        )
                    ),
                )
                try:
                    with self.assertRaises((KeyError, ValueError)):
                        gateway.forward(self.payload, self.headers)
                    self.assertTrue(meter.blocked)
                    self.assertEqual(meter.spent, 0)
                finally:
                    gateway.close()
                    meter.close()

    def test_restart_refuses_to_replay_an_unsettled_dispatch(self):
        self.journal.reserve(self.payload, role="solver")
        self.journal.close()
        restored = Spending(self.path, dollars="1", model="claude-haiku-5-5")
        self.addCleanup(restored.close)
        with self.assertRaises(PermissionError):
            restored.reserve(self.payload, role="solver")

    def test_altered_journal_and_changed_allowance_refuse(self):
        self.journal.reserve(self.payload, role="solver")
        self.journal.close()
        with self.assertRaises(PermissionError):
            Spending(self.path, dollars="2", model="claude-haiku-5-5")
        rows = [json.loads(line) for line in self.path.read_text().splitlines()]
        rows[-1]["reserved_usd"] = "0"
        self.path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        with self.assertRaises(PermissionError):
            Spending(self.path, dollars="1", model="claude-haiku-5-5")

    def test_missing_cache_fields_cannot_establish_a_known_uncached_price(self):
        gateway = self.gateway(
            lambda _: httpx.Response(
                200,
                headers={"request-id": "id"},
                json={
                    "model": "claude-haiku-5-5",
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                },
            )
        )
        with self.assertRaises((ValueError, KeyError)):
            gateway.forward(self.payload, self.headers)
        self.assertTrue(self.journal.blocked)
        self.assertTrue(self.journal.pending)

    def test_native_default_is_priced_separately_without_lowering_its_output_limit(self):
        gateway = self.gateway(
            lambda _: httpx.Response(
                200,
                headers={"request-id": "native-id"},
                json=self.response(model="claude-haiku-5-5-20261007"),
            )
        )
        gateway.forward(
            {**self.payload, "model": "claude-haiku-5-5", "max_tokens": 8192},
            {**self.headers, "x-factory-role": "loom"},
        )
        self.assertEqual(str(self.journal.spent), "0.00002")
        row = self.journal.rows[-1]
        self.assertEqual(row["request_model"], "claude-haiku-5-5")
        self.assertEqual(row["response_model"], "claude-haiku-5-5-20261007")
        self.assertEqual(row["input_usd_per_million"], "0.1")
        self.assertEqual(row["output_usd_per_million"], "0.5")

    def test_inflight_settlement_and_failure_keep_the_reserved_phase(self):
        self.journal.phase = "setup"
        ticket = self.journal.reserve(self.payload, role="solver")
        self.journal.phase = "live:7"
        self.journal.settle(ticket, self.response(), "phase-id")
        self.assertEqual(self.journal.rows[-1]["phase"], "setup")
        ticket = self.journal.reserve(self.payload, role="judge")
        self.journal.phase = "cleanup"
        self.journal.unknown(ticket, "ReadTimeout")
        self.assertEqual(self.journal.rows[-1]["phase"], "live:7")

    def test_failed_fsync_poison_prevents_any_later_dispatch(self):
        with patch(
            "examples.software_factory.harbor.spending.os.fsync",
            side_effect=OSError("disk failure"),
        ):
            with self.assertRaises(OSError):
                self.journal.reserve(self.payload, role="solver")
        with self.assertRaises(PermissionError):
            self.journal.reserve(self.payload, role="solver")

    def test_provider_request_id_cannot_be_billed_twice_across_restart(self):
        ticket = self.journal.reserve(self.payload, role="solver")
        self.journal.settle(ticket, self.response(), "same-provider-id")
        self.journal.close()
        restored = Spending(self.path, dollars="1", model="claude-haiku-5-5")
        self.addCleanup(restored.close)
        ticket = restored.reserve(self.payload, role="judge")
        with self.assertRaises((ValueError, PermissionError)):
            restored.settle(ticket, self.response(), "same-provider-id")
        self.assertEqual(str(restored.spent), "0.00002")
        self.assertTrue(restored.blocked)
        self.assertTrue(restored.pending)

    def test_only_allowlisted_usage_reaches_the_spending_journal(self):
        gateway = self.gateway(
            lambda _: httpx.Response(
                200,
                headers={"request-id": "usage-id"},
                json=self.response(private_debug="PRIVATE_PROVIDER_DEBUG"),
            )
        )
        result = gateway.forward(self.payload, self.headers)
        self.assertEqual(result.json()["usage"]["private_debug"], "PRIVATE_PROVIDER_DEBUG")
        self.assertNotIn("PRIVATE_PROVIDER_DEBUG", self.path.read_text())

    def test_summary_retains_pending_and_unattributed_native_costs(self):
        ticket = self.journal.reserve({**self.payload, "model": "claude-haiku-5-5"}, role="loom")
        self.journal.settle(ticket, self.response(model="claude-haiku-5-5"), "native-summary")
        self.journal.phase = "live:2"
        self.journal.reserve(self.payload, role="solver")
        summary = self.journal.summary()
        self.assertEqual(summary["requests"], 2)
        self.assertEqual(summary["known_requests"], 1)
        self.assertEqual(summary["pending_requests"], 1)
        self.assertGreater(summary["pending_reserved_usd"], 0)
        self.assertEqual(summary["by_role"]["loom"]["spent_usd"], 0.00002)
        self.assertEqual(summary["unattributed_requests"], 1)
        self.assertFalse(summary["complete"])

    def test_actual_http_forwarding_preserves_body_usage_ids_and_strips_private_headers(self):
        seen = []

        def provider(request):
            seen.append(request)
            return httpx.Response(200, headers={"request-id": "wire-id"}, json=self.response())

        gateway = self.gateway(provider)
        port = gateway.start(host="127.0.0.1")
        raw = json.dumps(self.payload, indent=2).encode()
        response = httpx.post(
            f"http://127.0.0.1:{port}/v1/messages",
            content=raw,
            headers={
                **self.headers,
                "X-Factory-Order": "2",
                "X-Factory-Org": "episode",
                "X-Factory-Namespace": "working",
                "X-Factory-Feature": "memory.set",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["request-id"], "wire-id")
        self.assertEqual(response.json(), self.response())
        self.assertEqual(seen[0].content, raw)
        self.assertFalse(any(name.startswith("x-factory-") for name in seen[0].headers))
        reserved = next(row for row in self.journal.rows if row["event"] == "reserved")
        self.assertEqual(reserved["attribution"]["namespace"], "working")
        self.assertEqual(reserved["input_token_bound"], len(raw) + 4096)

    def test_invalid_roles_and_nonfinite_or_duplicate_json_do_not_dispatch(self):
        seen = []
        gateway = self.gateway(lambda request: seen.append(request))
        for role, model in (
            ("solver", "claude-haiku-4-5"),
            ("judge", "claude-haiku-4-5"),
            ("loom", "claude-haiku-4-5"),
            ("other", "claude-haiku-5-5"),
        ):
            with self.subTest(role=role, model=model), self.assertRaises(PermissionError):
                gateway.forward(
                    {**self.payload, "model": model}, {**self.headers, "x-factory-role": role}
                )
        port = gateway.start(host="127.0.0.1")
        for raw in (
            b'{"model":"other","model":"claude-haiku-5-5","max_tokens":10}',
            b'{"model":"claude-haiku-5-5","max_tokens":NaN}',
        ):
            response = httpx.post(
                f"http://127.0.0.1:{port}/v1/messages", content=raw, headers=self.headers
            )
            self.assertEqual(response.status_code, 503)
        self.assertEqual(seen, [])
        self.assertFalse(any(row["event"] == "reserved" for row in self.journal.rows))

    def test_http_provider_error_never_exposes_private_payload_and_settles_unbilled(self):
        seen = []

        def provider(request):
            seen.append(request)
            return httpx.Response(500, json={"error": "UPSTREAM_SECRET", "request": self.payload})

        gateway = self.gateway(provider)
        port = gateway.start(host="127.0.0.1")
        for _ in range(2):
            response = httpx.post(
                f"http://127.0.0.1:{port}/v1/messages", json=self.payload, headers=self.headers
            )
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("UPSTREAM_SECRET", response.text)
            self.assertNotIn("Fix the issue", response.text)
        self.assertEqual(len(seen), 2)
        self.assertFalse(self.journal.pending)
        self.assertNotIn("UPSTREAM_SECRET", self.path.read_text())

    def test_secret_echo_in_attribution_or_success_response_is_refused(self):
        gateway = self.gateway(
            lambda _: httpx.Response(
                200,
                headers={"request-id": "safe-id"},
                json=self.response(private_debug="UPSTREAM_SECRET"),
            )
        )
        with self.assertRaises(ValueError):
            gateway.forward(self.payload, {**self.headers, "x-factory-feature": "UPSTREAM_SECRET"})
        self.assertNotIn("UPSTREAM_SECRET", self.path.read_text())
        with self.assertRaises(ValueError):
            gateway.forward(self.payload, self.headers)
        self.assertNotIn("UPSTREAM_SECRET", self.path.read_text())

    def test_solver_and_judge_clients_use_opaque_route_with_real_usage_unchanged(self):
        from examples.software_factory.factory.anthropic_provider import AnthropicProvider

        seen = []

        def provider(request):
            seen.append(request)
            return httpx.Response(
                200,
                headers={"request-id": f"actual-{len(seen)}"},
                json={**self.response(), "stop_reason": "end_turn"},
            )

        gateway = self.gateway(provider)
        port = gateway.start(host="127.0.0.1")
        for role in ("solver", "judge"):
            client = AnthropicProvider(
                "private-gate",
                "claude-haiku-5-5",
                approved_model_id="claude-haiku-5-5",
                base_url=f"http://127.0.0.1:{port}",
                role=role,
                order=2 if role == "solver" else None,
            )
            try:
                result = client.step([], [], 100)
            finally:
                client.close()
            self.assertEqual(result["usage"], self.response()["usage"])
            self.assertEqual(result["provider_request_id"], f"actual-{len(seen)}")
            self.assertEqual(result["retries"], 0)
        reservations = [row for row in self.journal.rows if row["event"] == "reserved"]
        self.assertEqual([row["role"] for row in reservations], ["solver", "judge"])
        self.assertEqual(reservations[0]["attribution"]["order"], "2")
        for request in seen:
            self.assertEqual(
                set(json.loads(request.content)), {"model", "messages", "tools", "max_tokens"}
            )

    def test_journal_is_exclusive_and_empty_allowance_is_frozen(self):
        with self.assertRaises(BlockingIOError):
            Spending(self.path, dollars="1", model="claude-haiku-5-5")
        self.journal.close()
        with self.assertRaises(PermissionError):
            Spending(self.path, dollars="2", model="claude-haiku-5-5")

    def test_cancelled_upstream_keeps_reservation_and_blocks_all_future_requests(self):
        def interrupted(_):
            raise KeyboardInterrupt

        gateway = self.gateway(interrupted)
        with self.assertRaises(KeyboardInterrupt):
            gateway.forward(self.payload, self.headers)
        self.assertTrue(self.journal.pending)
        self.assertTrue(self.journal.blocked)

    def test_unpriced_media_hosted_tools_and_cache_categories_refuse_before_dispatch(self):
        seen = []
        gateway = self.gateway(lambda request: seen.append(request))
        requests = [
            {
                **self.payload,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {"type": "url", "url": "https://example.com/image"},
                            }
                        ],
                    }
                ],
            },
            {**self.payload, "tools": [{"type": "web_search_20250305", "name": "web_search"}]},
            {**self.payload, "cache_control": {"type": "ephemeral", "ttl": "2h"}},
            {**self.payload, "service_tier": "priority"},
        ]
        for payload in requests:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                gateway.forward(payload, self.headers)
        self.assertEqual(seen, [])
        self.assertFalse(any(row["event"] == "reserved" for row in self.journal.rows))
