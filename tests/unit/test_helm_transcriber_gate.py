"""The chart's transcriber: what its pods can be reached by and reach, in both backends."""

from __future__ import annotations

import shutil

import pytest


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
def test_the_charts_transcriber_reaches_nothing_or_only_its_endpoint() -> None:
    from scripts.gates import helm_transcriber_isolation

    helm_transcriber_isolation.main()
