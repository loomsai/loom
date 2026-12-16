"""The independent client must find the tool and return the seeded memory."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.gates import docker_quickstart_smoke as smoke


class DockerMcpSmokeTests(unittest.TestCase):
    def test_reads_the_seed_using_the_json_http_client_contract(self) -> None:
        result = {"structuredContent": {"found": True, "value": "seed"}}
        with patch.object(
            smoke.subprocess,
            "check_output",
            side_effect=[
                json.dumps({"result": {"tools": [{"name": "loom_memory_get"}]}}),
                json.dumps({"result": result}),
            ],
        ) as invoke:
            smoke.smoke_mcp(Path("inspector"), "http://127.0.0.1:7777", "seed")
        listing, call = invoke.call_args_list
        prefix = [
            "inspector",
            "--cli",
            "http://127.0.0.1:7777/mcp",
            "--transport",
            "http",
            "--format",
            "json",
        ]
        self.assertEqual(listing.args[0], [*prefix, "--method", "tools/list"])
        self.assertEqual(
            call.args[0][:-1],
            [
                *prefix,
                "--method",
                "tools/call",
                "--tool-name",
                "loom_memory_get",
                "--tool-args-json",
            ],
        )
        self.assertEqual(
            json.loads(call.args[0][-1]),
            {"namespace": "local", "agent": "docker-smoke", "memory_key": "docker/smoke"},
        )
        for invoked in invoke.call_args_list:
            self.assertEqual(invoked.kwargs, {"text": True, "timeout": 45})

    def test_missing_tool_refuses_before_a_call(self) -> None:
        with patch.object(
            smoke.subprocess, "check_output", return_value='{"result":{"tools":[]}}'
        ) as invoke:
            with self.assertRaisesRegex(AssertionError, "memory read tool is missing"):
                smoke.smoke_mcp(Path("inspector"), "http://127.0.0.1:7777", "seed")
        self.assertEqual(invoke.call_count, 1)

    def test_tool_error_missing_memory_and_wrong_value_fail(self) -> None:
        for result in [
            {"isError": True, "structuredContent": {"found": True, "value": "seed"}},
            {"structuredContent": {"found": False, "value": "seed"}},
            {"structuredContent": {"found": True, "value": "different"}},
        ]:
            with (
                self.subTest(result=result),
                patch.object(
                    smoke.subprocess,
                    "check_output",
                    side_effect=[
                        '{"result":{"tools":[{"name":"loom_memory_get"}]}}',
                        json.dumps({"result": result}),
                    ],
                ),
                self.assertRaises(AssertionError),
            ):
                smoke.smoke_mcp(Path("inspector"), "http://127.0.0.1:7777", "seed")

    def test_malformed_json_fails(self) -> None:
        with patch.object(smoke.subprocess, "check_output", return_value="not JSON"):
            with self.assertRaises(json.JSONDecodeError):
                smoke.smoke_mcp(Path("inspector"), "http://127.0.0.1:7777", "seed")

    def test_failed_and_timed_out_client_commands_propagate(self) -> None:
        for error in [
            subprocess.CalledProcessError(5, ["inspector"]),
            subprocess.TimeoutExpired(["inspector"], 45),
        ]:
            for prefix in [[], ['{"result":{"tools":[{"name":"loom_memory_get"}]}}']]:
                with (
                    self.subTest(error=type(error).__name__, call=len(prefix)),
                    patch.object(smoke.subprocess, "check_output", side_effect=[*prefix, error]),
                    self.assertRaises(type(error)),
                ):
                    smoke.smoke_mcp(Path("inspector"), "http://127.0.0.1:7777", "seed")
