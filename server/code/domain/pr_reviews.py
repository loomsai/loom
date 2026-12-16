"""How many PRs one answer reads review comments for. `code.history` answers at most
this many PRs, so the review read covers each PR it returns."""

# not a setting: the wire bound on code.history's `limit`, and the review read's PR cap
MAX_PRS = 50
