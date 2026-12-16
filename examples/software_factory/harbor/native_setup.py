"""Trusted setup commands executed only inside the owned Loom container."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import io
import json
import subprocess
import sys
from pathlib import Path

MEMORY_LOOP = "--memory-loop"
EXTRACTION_QUEUE = "--extraction-queue"


def memory_diagnostics():
    return {
        name: path.read_text()
        for name in ("memory.events", "memory.peak", "memory.max")
        if (path := Path("/sys/fs/cgroup") / name).is_file()
    }


def external(request):
    operation = request["operation"]
    body = request.get("body", {})
    if operation == "start_memory_worker":
        extraction_queue = body.get("extraction_queue") is True
        command = [
            "/opt/venv/bin/python",
            "-m",
            "examples.software_factory.harbor.native_setup",
            MEMORY_LOOP,
        ]
        if extraction_queue:
            command.append(EXTRACTION_QUEUE)
        log = open("/app/var/factory-memory-links.log", "ab", buffering=0)
        child = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        log.close()
        receipt = {
            "pid": child.pid,
            "module": "server.memory.workers.code_links",
            "function": "run_pass",
            "interval": "product-default",
            "container_owned": True,
        }
        if extraction_queue:
            from server.settings import settings

            receipt["extraction_queue"] = {
                "module": "server.memory.workers.extraction_queue",
                "function": "run_pass",
                "interval_s": settings.extraction_queue_interval_seconds,
            }
        return receipt
    if operation in {"mint", "mint_setup"}:
        command = [
            "/opt/venv/bin/loom",
            "mint-token",
            "--subject",
            body["subject"],
            "--org",
            body["org"],
            "--ttl-days",
            "1",
            "--json",
        ]
        if operation == "mint_setup":
            command.extend(["--namespaces", *body["namespaces"], "--roles", "admin"])
        else:
            for namespace, role in body["ns_roles"].items():
                command.extend(["--namespace-role", namespace + "=" + role])
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        summary = json.loads(result.stdout)
        valid_roles = (
            summary.get("namespaces") == body["namespaces"] and summary.get("roles") == ["admin"]
            if operation == "mint_setup"
            else summary.get("ns_roles") == body["ns_roles"]
        )
        if summary.get("org") != body["org"] or not valid_roles:
            raise PermissionError("Native mint returned different scopes")
        return summary
    if operation in {"init", "backfill"}:
        command = [
            "/opt/venv/bin/loom",
            "code",
            operation,
            "--org",
            body["org"],
            "--namespace",
            body["namespace"],
        ]
        if operation == "backfill":
            command += [
                "--commit",
                body["commit"],
                "--no-fetch",
                "--embed",
                "--edges-second-pass",
                "--concurrency",
                "1",
            ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=True)
        except subprocess.CalledProcessError as error:
            diagnostics = {
                "returncode": error.returncode,
                "stdout": error.stdout,
                "stderr": error.stderr,
                "cgroup": memory_diagnostics(),
            }
            print(json.dumps(diagnostics), file=sys.stderr)
            raise
        return {
            "operation": operation,
            "exit_code": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "cgroup": memory_diagnostics(),
        }
    raise ValueError("Unknown external setup operation")


async def execute(request):
    operation = request["operation"]
    body = request.get("body", {})
    if operation in {"mint", "mint_setup", "init", "backfill", "start_memory_worker"}:
        return await asyncio.to_thread(external, request)
    from server.core.ch import get_client, set_query_tag
    from server.wiring import wire

    # The operations below run server code in this process, so it wires the seams first:
    # the link pass's rename revisions write memory through the required-suite reader
    # and the retention stamper.
    wire()
    client = get_client()
    await client.connect()
    set_query_tag("bench.factory.native_setup." + operation)
    try:
        if operation == "worker":
            from server.code.app.memory_links import checked_head
            from server.memory.workers.code_links import run_pass

            result = await run_pass()
            if result.get("errors") != 0:
                raise RuntimeError("Native memory link pass failed")
            return {
                "operation": "memory_code_links",
                "result": result,
                "checked_head": await checked_head(body["org"], body["namespace"]),
            }
        if operation == "scip_apply":
            from server.code.workers.scip_apply import run_pass

            result = dataclasses.asdict(await run_pass())
            if result["errors"] or result["batches_failed"]:
                raise RuntimeError("Native SCIP apply failed")
            return result
        if operation == "producer_metadata":
            from server.code.workers.scip_apply import watermark_key_for

            return {"watermark_key": watermark_key_for(body["producer"])}
        if operation == "audit":
            from examples.software_factory.harbor.index_setup import audit_index

            return await audit_index(body)
        if operation == "retire_deleted_paths":
            from examples.software_factory.harbor.index_setup import retire_deleted_paths

            return await retire_deleted_paths(body)
        if operation == "anchor_fingerprints":
            from examples.software_factory.harbor.anchors import capture

            return await capture(body)
        if operation == "embedding":
            from pathlib import Path

            from server.core.llm_provider import DEFAULT_MODEL_BY_PROVIDER
            from server.embedding.embedder import get_embedder
            from server.embedding.local import LocalEmbedder
            from server.embedding.local_models import PINNED, _source, model_dir
            from server.settings import settings

            pin = PINNED["bge-small"]
            where = Path(settings.local_embedding_model_dir) / "bge-small" / pin.revision
            if not all((where / name).is_file() for name in pin.files):
                raise PermissionError("Pinned embedding weights must already be in the image")
            model_dir("bge-small")
            embedder = get_embedder()
            if (
                not isinstance(embedder, LocalEmbedder)
                or settings.embedding_model != "local:bge-small"
                or settings.llm_provider != "anthropic"
                or settings.llm_model != DEFAULT_MODEL_BY_PROVIDER["anthropic"]
                or not settings.require_real_providers
            ):
                raise PermissionError("Runtime providers differ from the public plan")
            return {
                "embedding_model": embedder.model_name,
                "dimension": embedder.dim,
                "source": _source("bge-small"),
                "revision": pin.revision,
                "files": pin.files,
                "provider": "local",
                "llm_provider": settings.llm_provider,
                "llm_model": settings.llm_model,
                "require_real_providers": True,
            }
        if operation == "source_identity":
            import hashlib
            from pathlib import Path

            def hashes():
                return {
                    path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                    for path in body["paths"]
                }

            return await asyncio.to_thread(hashes)
        raise ValueError("Unknown trusted setup operation")
    finally:
        await client.disconnect()


async def memory_loop(*, extraction_queue: bool = False):
    """The runtime's one background loop, since its server runs no workers: the
    code-link pass and, for the corrections study, the extraction queue that replays
    the plugin's deferred session memory. The event emitter starts first, because a
    replay bills itself through it and an emitter that never started writes nothing.
    It is a process entry point, so it wires the seams first: without the required-suite
    reader every replay that writes new content is refused."""
    from server.core.ch import get_client
    from server.observability import get_emitter
    from server.wiring import wire

    wire()
    client = get_client()
    await client.connect()
    emitter = get_emitter()
    await emitter.start()
    try:
        # A task group: when one loop fails, the other stops before the client goes.
        async with asyncio.TaskGroup() as group:
            group.create_task(_code_links_loop())
            if extraction_queue:
                group.create_task(_extraction_queue_loop())
    finally:
        await emitter.stop()
        await client.disconnect()


async def _code_links_loop():
    from server.core.ch import set_query_tag
    from server.memory.workers.code_links import run_pass
    from server.settings import settings

    while True:
        set_query_tag("bench.factory.native_memory_loop")
        await run_pass()
        await asyncio.sleep(settings.memory_code_links_interval_seconds)


async def _extraction_queue_loop():
    from server.core.ch import set_query_tag
    from server.memory.workers.extraction_queue import run_pass
    from server.settings import settings

    while True:
        set_query_tag("bench.factory.native_extraction_queue")
        try:
            await run_pass()
        except Exception as error:  # noqa: BLE001 — one failed pass must not stop the queue for the rest of the study
            print(json.dumps({"extraction_queue_pass": type(error).__name__}), flush=True)
        await asyncio.sleep(settings.extraction_queue_interval_seconds)


def main():
    if sys.argv[1:2] == [MEMORY_LOOP]:
        options = sys.argv[2:]
        if options not in ([], [EXTRACTION_QUEUE]):
            raise SystemExit(f"usage: native_setup {MEMORY_LOOP} [{EXTRACTION_QUEUE}]")
        asyncio.run(memory_loop(extraction_queue=options == [EXTRACTION_QUEUE]))
        return
    request = json.load(sys.stdin)
    # Native CLI progress is captured separately; stdout remains one JSON receipt.
    with contextlib.redirect_stdout(io.StringIO()):
        result = asyncio.run(execute(request))
    print(json.dumps(result, default=str))


if __name__ == "__main__":
    main()
