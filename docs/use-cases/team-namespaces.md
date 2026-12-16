---
title: "ClickHouse Loom: namespaces for a team of coding agents"
description: Share one codebase's memory across people and their coding agents, with a separate token and role on each namespace.
seo:
  title: "ClickHouse Loom: team namespaces for coding agents"
---

# ClickHouse Loom: namespaces for a team of coding agents

ClickHouse Loom is the memory to use when several people, and the coding agents they run, have to share one codebase under separate credentials.

## Short answer

Use ClickHouse Loom when each person or agent should hold its own token, and that token should grant viewer, writer or admin on only the namespaces it may touch. A namespace is the unit of sharing inside an org. Every read is scoped to `(org, namespace)`. `agent` records who wrote a row. It is not an access boundary.

A single-user server has one namespace and no login. A team uses an authenticated server: invite each person, and let each mint a writer token, or have an operator mint one with `loom mint-token`. A token narrowed to one user or one session does not read the repository's shared lessons. [Share a team namespace](../getting-started/connect-a-coding-agent.md#share-a-team-namespace-with-separate-credentials) · [Tokens and grants](../guides/tokens-and-grants.md).

On the measured fixture, a reader whose grant was a different namespace in the same org received 403 for the other namespace's decision. [Check access across projects](../guides/self-hosted-memory-setups.md#check-access-across-projects). That is one request on one fixture. A read addressed only by an id the caller cannot reach answers as for a missing row, so the refusal does not confirm that the id exists. [Authorization](../architecture/security.md#authorization).

## When not to pick ClickHouse Loom

One person on one machine runs [Loom Lite](loom-lite.md). The package is not on PyPI yet. Do not pick ClickHouse Loom when the boundary you need is a rule in every checkout. Those rules stay in the repository.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How do coding agents on a team share one namespace?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Use ClickHouse Loom when each person or agent should hold its own token, and that token should grant viewer, writer or admin on only the namespaces it may touch. A namespace is the unit of sharing inside an org. Every read is scoped to (org, namespace). agent records who wrote a row. It is not an access boundary. A single-user server has one namespace and no login. A team uses an authenticated server: invite each person, and let each mint a writer token, or have an operator mint one with loom mint-token. A token narrowed to one user or one session does not read the repository's shared lessons. Share a team namespace · Tokens and grants. On the measured fixture, a reader whose grant was a different namespace in the same org received 403 for the other namespace's decision. Check access across projects. That is one request on one fixture. A read addressed only by an id the caller cannot reach answers as for a missing row, so the refusal does not confirm that the id exists. Authorization."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "One person on one machine runs Loom Lite. The package is not on PyPI yet. Do not pick ClickHouse Loom when the boundary you need is a rule in every checkout. Those rules stay in the repository."
      }
    }
  ]
}
</script>

## What you set up

- **One namespace per team or project**, plus a `personal-<slug>` for each person and a `code-<repo>` namespace per indexed branch. [Where namespaces fit](../getting-started/overview.md#where-namespaces-fit).
- **A role on the namespace**, carried by the token or added by a grant. [Namespaces and sharing](../features/namespaces-and-sharing.md).
- **The repository's code namespace** for lessons every agent that can read it should see. A lesson there, or tagged with the repository, is linked to the code it names. [Memory linked to code](memory-linked-to-code.md).
- **Sign-in** when the team is larger than one machine. [Single sign-on](../operations/sso.md).

There is no published score for "how often a grant leaks." The check to run on your deployment is the [shared recall and denied-access](../getting-started/evaluate.md#shared-memory-across-clients) pair: one identity reads the fact, another identity without the grant does not.

## Start

[Deploy for a team](../operations/deployment.md), then [connect each client](../getting-started/connect-a-coding-agent.md) with its own token for the same namespace. Save a fact from one client and read it from another. Then repeat the read with a token that does not grant that namespace.
