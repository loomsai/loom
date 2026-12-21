"""A component that lists its egress destinations reaches only those, and every
other Loom pod keeps the any-address rule (`scripts/gates/helm_component_egress.py`)."""

from __future__ import annotations

import shutil

import pytest

from scripts.gates import helm_component_egress


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
def test_listed_components_reach_only_their_destinations() -> None:
    helm_component_egress.main()
