"""The chart's workers StatefulSet: a claim per pod from a stable template, deleted with
its ordinal, a publish without a surge, and the web cache unchanged
(`scripts/gates/helm_workers.py`)."""

from __future__ import annotations

import shutil

import pytest

from scripts.gates import helm_workers


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
def test_the_workers_keep_their_cache_on_a_claim_per_pod() -> None:
    helm_workers.main()
