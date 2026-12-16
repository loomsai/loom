"""The served-status fixture seeds, checks and replays on a real server.

Two copies of `bench/fixtures/served_status/` are seeded; each passes the seeder's own
checks (statuses, the stale-mirror restamp, the dedup counts, the moved-key seat and the
orphan drop). A default search for every query then serves no row the corpus expects to
be hidden, judged by row identity (key and session), since a superseded row shares its
key with its successor. retrieval_recall over the two copies gives a stable list of
queries, and a second run over one copy agrees with the other on it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

import bench.served_status_fixture as ssf
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[2]
HIDDEN = {"duplicate", "superseded", "proposed", "deleted"}


def _recall(base_url: str, token: str, state: dict[str, Any], dataset: Path, out: Path) -> None:
    cmd = [sys.executable, str(ROOT / "bench" / "retrieval_recall.py")]
    cmd += ["--dataset", str(dataset), "--base-url", base_url, "--token", token]
    cmd += ["--org", state["org"], "--namespace", state["namespace"], "--out", str(out)]
    cmd += ["--param", "reinforcement_weight=0", "--param", "auto_touch=false"]
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    done = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]


async def test_two_seeded_copies_hide_every_hidden_row_and_replay_alike(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    org = unique_org("served-status")
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    ch = ch_client_from_env()  # skips without LOOM_CH_HOST
    questions = ssf.load_questions()
    states: list[dict[str, Any]] = []
    async with httpx.AsyncClient() as client:
        post = ssf.poster(client, control_plane_url, token)
        try:
            for name in ("a", "b"):
                path = tmp_path / f"{name}.json"
                code = await ssf.seed(post, ch, path, org=org, base_url=control_plane_url)
                assert code == 0, f"seed of copy {name} failed"
                states.append(json.loads(path.read_text()))

            for state in states:
                hidden = {
                    (r["key"], r["session_id"])
                    for r in state["rows"]
                    if r["expect_status"] in HIDDEN
                }
                assert hidden
                for q in questions:
                    hits = await ssf.search(post, org, state["namespace"], q["query"])
                    served = {(h["memory_key"], h.get("session_id") or ssf.ANON) for h in hits}
                    assert not served & hidden, (q["query"], served & hidden)
                assert await ssf.verify(post, state) == 0

            runs: dict[str, dict[str, Path]] = {}
            for name, state in (("a", states[0]), ("b", states[1]), ("a2", states[0])):
                runs[name] = {}
                for dataset in ssf.QUERY_FILES:
                    out = tmp_path / f"{name}-{dataset.stem}.csv"
                    _recall(control_plane_url, token, state, dataset, out)
                    runs[name][dataset.stem] = out
            for dataset in ssf.QUERY_FILES:
                stable = tmp_path / f"stable-{dataset.stem}.json"
                a, b = runs["a"][dataset.stem], runs["b"][dataset.stem]
                assert ssf.compare(a, b, write_stable=stable) == 0
                listed = json.loads(stable.read_text())
                assert len(listed) * 2 >= len(json.loads(dataset.read_text())["questions"])
                assert ssf.compare(runs["a2"][dataset.stem], b, only_stable=stable) == 0
            for state in states:
                assert await ssf.verify(post, state) == 0
        finally:
            for state in states:
                await ssf.erase(post, state)
