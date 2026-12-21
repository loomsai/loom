"""The controls of a source's details in Library → Sources against a running server: each
sends the body the dashboard builds, and the answer is the one the same call gets over MCP.

Explain access posts `{consumer, org, namespace, item, principal}` (`explainAccess`,
frontend/src/api/knowledgeSources.ts) and shows only `reads` and `codes` of the answer. The
item is `leak_probe`'s mirrored copy, whose list names only `READER`. Skips on a server
without sign-in and runs in CI's auth-on step."""

from __future__ import annotations

import json

from tests.integration.fixtures.access import READER, Principal, Probe
from tests.integration.test_access_explain import ADMIN, _body, _http, _mcp
from tests.integration.test_access_explain import probe as probe  # the fixture

# What the dashboard adds to every body it posts: the transport reads it, and no answer
# names it as ignored.
DASHBOARD = {"consumer": "loom-ui"}


def test_explain_access_answers_the_same_codes_to_the_dashboard_call_and_loom_op(
    probe: Probe,
) -> None:
    """Fails when the dashboard's body is not applied whole, when its answer and `loom_op`'s
    differ in `reads` or `codes`, when either names the item's title or text, or when a
    writer of the namespace is answered."""
    admin = probe.bearer(ADMIN)
    # A person of the namespace with a verified email whom the copy's list leaves out.
    probe.bearer(Principal("bob"))
    reads = {READER.email: True, "bob@example.com": False}
    for principal, expected in reads.items():
        body = _body(probe, probe.address, principal)
        dashboard = _http(probe.base, admin, {**DASHBOARD, **body})
        assert dashboard.status_code == 200, dashboard.text[:300]
        answer = dashboard.json()
        assert not answer.get("ignored_args"), answer
        assert answer["reads"] is expected and answer["codes"], (principal, answer)
        agent = _mcp(probe.base, admin, body)
        assert {"reads": agent["reads"], "codes": agent["codes"]} == {
            "reads": answer["reads"],
            "codes": answer["codes"],
        }, principal
        for trace in (probe.word, probe.title):
            assert trace not in dashboard.text + json.dumps(agent), (principal, trace)

    writer = probe.bearer(Principal("wes", ("writer",)))
    refused = _http(probe.base, writer, {**DASHBOARD, **_body(probe, probe.address, READER.email)})
    assert refused.status_code == 403, refused.text[:300]
