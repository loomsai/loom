"""A tracker.* input that names no org acts in the caller's org, as other ops do: only
code.* inputs default to their plane's org. The namespace stays required."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from server.code.app.common import plane_org_for
from server.settings import settings
from server.tracker.api.models import TrackerDuplicateCheckInput, TrackerSimilarInput


def test_tracker_inputs_default_org_but_still_require_namespace() -> None:
    assert TrackerSimilarInput(namespace="tracker-clickhouse", text="x").org == ""
    assert TrackerDuplicateCheckInput(namespace="clickgap-public", title="t").org == ""
    with pytest.raises(ValidationError) as e:
        TrackerDuplicateCheckInput(title="t")  # type: ignore[call-arg]
    assert any(err["loc"] == ("namespace",) for err in e.value.errors())


def test_plane_org_for_names_only_the_code_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_org", "acme-code")
    assert plane_org_for("code.impact") == "acme-code"
    assert plane_org_for("tracker.duplicate_check") == ""
    assert plane_org_for("tracker.similar") == ""
    assert plane_org_for("memory.search") == ""


@pytest.mark.asyncio
async def test_bound_input_keeps_the_org_it_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.tracker.app import common as tcommon

    # a tracker namespace answers itself: no rebinding, and the org stays as given
    monkeypatch.setattr(
        "server.tracker.domain.namespaces.tracker_namespace", lambda org, ns: object()
    )
    for org in ("acme", "other"):
        out = await tcommon._bound_input(
            TrackerSimilarInput(org=org, namespace="tracker-clickhouse", text="x")
        )
        assert out.org == org and out.namespace == "tracker-clickhouse"
