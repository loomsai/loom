"""The sign-in, sign-up and invitation models keep their credentials out of `repr`, so
a model that reaches a log line or a traceback never prints a password, a token, a claim
code or an invitation's secret; the wire shape is unchanged."""

from __future__ import annotations

from datetime import datetime

from server.auth.login import LoginInput, LoginOutput
from server.auth.self_signup import AgentSignupOutput, SelfSignupInput, SelfSignupOutput
from server.identity.api.models_grants import GrantsAcceptInviteInput, GrantsInviteOutput

_CANARY = "canary-credential-0123456789"


def test_credentials_stay_out_of_repr_and_in_the_payload() -> None:
    models = [
        LoginInput(identifier="avery@example.com", password=_CANARY),
        LoginOutput(
            token=_CANARY, subject="avery", org="o", namespaces=["n"], expires_at=datetime.now()
        ),
        SelfSignupInput(namespace="n", email="avery@example.com", password=_CANARY),
        SelfSignupOutput(token=_CANARY, namespace="n", org="o", subject="n"),
        AgentSignupOutput(
            token=_CANARY,
            namespace="agent-n",
            org="o",
            subject="sa:agent-n-abc123",
            claim_code=_CANARY + "-code",
            claim_url="https://loom.example/",
        ),
        # An invitation's secret admits whoever holds it, and the link carries it.
        GrantsAcceptInviteInput(org="o", namespace="n", secret=_CANARY),
        GrantsInviteOutput(outcome="invited", role="writer", link_path=_CANARY),
        GrantsInviteOutput(outcome="invited", role="writer", url=_CANARY),
    ]
    for m in models:
        assert _CANARY not in repr(m) and _CANARY not in str(m), type(m).__name__
        assert _CANARY in m.model_dump_json(), type(m).__name__
