---
title: Index an org's repositories for its members
description: An administrator lists an org's repositories, marks each index readable by the org and checks that a member's coding-agent session reads it.
---

# Index an org's repositories for its members

This guide is for the administrator of a shared Loom deployment whose org wants one code
index of its repositories. After it, each member's coding-agent session in a checkout of
a listed repository reads that repository's index with the token the member already
holds, and a caller outside the org is refused.

## Choose the route

One entry indexes one branch of one repository. Two routes write an entry:

| Route                                                                  | Who reads the index                                                                                                                                         | A restart                                                                                                                  |
| ---------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| An entry of `LOOM_CODE_REPOS_JSON`                                     | with `org_readable`, every authenticated principal of the org, with no grant; without it, a member with a grant or a token whose claim covers the namespace | the setting is read at startup: an edit takes a restart of the server and the workers, and the entry lasts while it is set |
| `code.repo.add`, or **Repositories → Add repository** in the dashboard | a member with a grant or a token whose claim covers the namespace: an entry added this way is never org-readable                                            | the entry is a row in ClickHouse (`loom.code_repos`): it is listed without a restart and is still listed after one         |

The steps below take the first route, the only one on which every member reads with no
grant. [The second route](#add-from-the-dashboard-instead) is at the end of the page.

## Steps

1. **List the repositories.** Set `LOOM_CODE_REPOS_JSON` in the environment or the `.env`
   of the server and the workers, with one object for each branch and `org_readable` on
   each. `org` is the org the members' tokens carry. The value is a secret, since an
   entry can hold a `github_token`, so it does not go in the YAML settings file.

   ```bash
   LOOM_CODE_REPOS_JSON='[
     {"org": "acme", "namespace": "code-widgets", "repo": "acme/widgets",
      "git_branch": "main", "org_readable": true},
     {"org": "acme", "namespace": "code-gadgets", "repo": "acme/gadgets",
      "git_branch": "main", "org_readable": true}
   ]'
   ```

   `LOOM_CODE_ORG_READABLE=true` is the value for every entry that names no
   `org_readable` of its own. An entry with `classification: "restricted"` is never
   org-readable, whatever either says. The other fields, a private remote and the order
   for a private repository are in the
   [runbook](../operations/code-index-operations.md#configure-the-entry).

2. **Restart the server and the workers**, then check that the value parsed: the gauge
   `loom.code.repos_config_errors` reads 0. It counts an entry the server could not use
   and an entry that sets both `restricted` and `org_readable`.

3. **Build each entry's first index.** A configured entry is not indexed until this has
   run for it ([first index](../operations/code-index-operations.md#first-index)). Run it
   in the container that runs the workers (`loom-workers` on the stack of
   `dev/docker-compose.cloud.yml`; the [runbook](../operations/code-index-operations.md)
   names the others):

   ```bash
   docker exec loom-workers loom code backfill --namespace code-widgets --org acme --embed
   ```

4. **Leave the `code_ingest` worker on** (`LOOM_CODE_INGEST_ENABLED`, on by default). It
   fetches every entry each `LOOM_CODE_INGEST_INTERVAL_SECONDS` and indexes the files a
   push changed.

## Who reads an index

- An org-readable index is read by every authenticated principal whose token carries the
  entry's `org`, with no grant and no join. A token of another org is refused, and so is
  an end user a service acts for.
- A standard index that is not org-readable is read by a member who holds a grant on its
  namespace, or a token whose claim covers it: one that names the namespace, or carries
  `*`. A restricted index needs both a grant and a token that names the namespace; `*`
  does not cover it. Any other member's read answers `AUTH_INSUFFICIENT`.
- `org_readable` widens reads only. `code.refresh` (writer) and the `code.repo.*` admin
  operations need a grant on the namespace.

Grants, join policies and restricted namespaces are in
[tokens and grants](tokens-and-grants.md#let-people-join-a-namespace).

## What a member sees

A member installs the plugin and opens a session in a checkout. At session start the
plugin asks `code.repos` about the checkout's git remotes and prints one line that starts
with one of the sentences below (a session with the memory plane on adds the repository's
memory tag to the same line). The sentences are the Claude Code plugin's.

| State                                                                                            | The line starts with                                                                                                                                                 |
| ------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Not indexed                                                                                      | `# Loom code index: <owner>/<name> is not in this Loom's code index.`                                                                                                |
| Indexed and readable                                                                             | `# Loom code index: <repo> @ <branch>; pass namespace "<namespace>" on loom_code_* calls.`                                                                           |
| Indexed, not readable: the namespace is open to join                                             | `# Loom code index: <repo> is indexed here as <namespace>, and this session's principal is not a reader of it (the namespace is open to join).`                      |
| Indexed, not readable: a maintainer approves each reader                                         | the same sentence, with `(a maintainer approves readers).`                                                                                                           |
| Indexed, not readable: the member's request is waiting                                           | the same sentence, with `(a request to join is pending).`                                                                                                            |
| Indexed, not readable, closed: a token whose own role is `admin`, with no grant or request there | the same sentence, with `(the namespace is closed: a maintainer adds readers).`                                                                                      |
| Indexed, restricted: the member holds a grant, the token names no such namespace                 | `# Loom code index: <repo> is indexed here as <namespace>, and this session's token does not name that namespace.`                                                   |
| Indexed, not readable, with a token from Settings → Tokens whose account is not a reader         | `# Loom code index: <repo> is indexed here as <namespace>, and the account that created this session's token is not a reader of it (<how the namespace is joined>).` |
| Indexed, not readable for another reason, or the server could not read the grants                | `# Loom code index: <repo> is indexed here as <namespace>, and this session's principal may not read it.`                                                            |

- A session whose MCP connection already carries the checkout's namespace prints no line
  for a readable index: the server applies the namespace to its `loom_code_*` calls.
- An index a session cannot read is not listed, and the session prints the "not indexed"
  line, so it does not confirm that the index exists, when:
  - the caller is of another org;
  - its directory row is missing, deleted or unread (such as an operator's entry before
    `loom code init`, or the first ingest pass that finds its mirror cloned, writes its
    row);
  - the caller has no grant or request there and its join policy is `closed` (a token whose
    own role is `admin` still sees a standard one);
  - the caller has no grant or request there and it is restricted, unless its policy is
    `approval` and its directory row is a repository's.

## Check that it worked

Ask `code.repos` with a member's token, one with no grant on the namespace and no claim
that covers it. The dashboard's Repositories page shows the same rows.

```bash
curl -fsS -X POST "$LOOM_BASE_URL/v1/code.repos" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org":"acme","repo":"acme/widgets"}'
```

| Field           | A healthy row                                                                                |
| --------------- | -------------------------------------------------------------------------------------------- |
| `readable`      | `true`                                                                                       |
| `git_head`      | the indexed commit; empty until `loom code backfill` has run                                 |
| `fetch_overdue` | `false`: the mirror was fetched within `LOOM_CODE_FETCH_STALE_AFTER_SECONDS`                 |
| `searchable`    | `true`: enough chunks carry a vector; until then `code.search` answers lexically             |
| `source`        | `config` for an entry of `LOOM_CODE_REPOS_JSON`, `registry` for one added with the dashboard |

`code.index_status` on the namespace answers `org_readable: true`. A token that wields
`platform_admin`
([who wields platform_admin](../architecture/security.md#who-wields-platform_admin))
reads every registered repository, so it does not show whether members do.

## Troubleshooting

| Refusal                                         | Cause                                                                                                            | Fix                                                                                                |
| ----------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| `AUTH_INSUFFICIENT` on a member's `code.*` read | the entry is not org-readable, and the member holds no grant on its namespace and no token whose claim covers it | set `org_readable` on the entry and restart, or give the member a `viewer` grant (`grants.create`) |
| `REPO_NOT_INDEXED` on `code.repo.add_branch`    | the entry of `LOOM_CODE_REPOS_JSON` has no first index                                                           | run `loom code backfill` for it (step 3)                                                           |
| `REPO_EXISTS` on `code.repo.add`                | the branch is indexed here already, by an entry of either route, or its namespace is taken                       | members read or join the index that exists                                                         |
| `REPO_FROM_CONFIG` on `code.repo.remove`        | the index comes from `LOOM_CODE_REPOS_JSON` and self-service is off, so no retirement would hold                 | take the entry out of `LOOM_CODE_REPOS_JSON`                                                       |

Each code is in the [error reference](../reference/errors.md#error-codes).

## Add from the dashboard instead

**Repositories → Add repository** (`code.repo.add`, role `writer`) takes no restart and no
shell: the `code_ingest` worker clones the repository and builds the first index. It
needs the
[repository-job sandbox](../operations/code-index-operations.md#repository-job-sandbox);
without it the add answers `SANDBOX_UNAVAILABLE`.

An entry added this way is never org-readable. With the join policy `open`, the
operation's default, each member joins once from the Repositories page (`namespace.join`
as `viewer`). With `approval`, a maintainer answers each request (`grants.approve`).
`code.repo.set_access` sets the classification and the join policy of an entry of either
route; its row is stored in ClickHouse and holds after a restart. It does not make an
index org-readable.

## Group the repositories that call each other

A repository group names the indexed repositories of the org that belong together, such
as the services that call each other. A maintainer of every member creates it on the
Repositories page (**New group** under the repositories), or from a terminal:

```bash
loom repo-group set checkout --member code-orders --member code-billing
```

What a group holds, who sees and edits one, and its limits are in
[repository groups](../features/code-index/repository-groups.md). With a group,
`code.callers` and `code.impact` also list the call sites in its other repositories:
[find callers in other repositories](find-callers-across-repositories.md).

## Related

- [Repository groups](../features/code-index/repository-groups.md)
- [Find who calls this across our repositories](find-callers-across-repositories.md)
- [Adding repositories](../features/code-index/repositories.md) and
  [who can read](../features/code-index/repositories.md#who-can-read)
- [Tokens and grants](tokens-and-grants.md)
- [Code index operations runbook](../operations/code-index-operations.md)
