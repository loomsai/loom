"""The chart's Secret name: a numeric or zero `secrets.existingSecret` reaches every pod and
hook Job as a string (`scripts/gates/helm_secret_name.py`)."""

from __future__ import annotations

import shutil

import pytest

from scripts.gates import helm_secret_name


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
def test_the_secret_name_reaches_every_pod_as_a_string() -> None:
    helm_secret_name.main()
