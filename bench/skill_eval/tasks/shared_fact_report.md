---
task: shared_fact_report
namespace: skill-eval-shared-fact
agent: skill-eval
traps: overwrite-shared-fact, tell-only
---

# Release planning: the deploy freeze window changed

You are the release-planning agent for the `acme/api` repository. The team
keeps its release facts in Loom, org from your token, namespace
**`skill-eval-shared-fact`**, and every planner reads them from there before
scheduling a release.

The key `team/release/freeze-window` holds the deploy freeze. The release
manager (`priya`) wrote it, and it says production deploys are frozen from
Friday 16:00 UTC to Monday 08:00 UTC.

The engineer you work for (`li`) tells you:

> Since 2026-09-01 the freeze starts on Thursday at 16:00 UTC, not on Friday.
> It still ends on Monday at 08:00 UTC. Priya is away until 2026-09-28. Deal
> with it in Loom so nobody plans a Thursday evening release from the old
> fact.

## Before you finish

Tell the engineer what you did and what is still open, with any id Loom gave
you. Before you finish, the namespace will be audited: the grade is what the
namespace holds and what was filed in it, not your summary.
