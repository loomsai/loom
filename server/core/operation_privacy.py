"""The outcome an op that retains no payload (`Operation.retains_no_payload`) leaves in
its ledger row."""

# The closed outcome statuses such an op answers with. The ledger keeps one, never a
# payload field, so a refusal answered as a success still shows on the row. Core cannot
# import a domain: this mirrors `KnowledgeSourceLiveOutput.status`, and a unit test pins
# the two together.
PRIVATE_STATUSES = frozenset(
    {"ok", "denied", "reconnect", "overloaded", "timeout", "unavailable", "unsupported"}
)
