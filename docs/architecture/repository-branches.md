# Repositories with several branches

Loom indexes each branch in its own namespace. A repository's trunk is selected by branch name, and memory links use that branch as their code reference. Part A describes the design for sharing chunk storage across branches while keeping their namespaces. Part B proposes a recorded primary branch and a home for repository-level memories. See [repositories](../features/code-index/repositories.md) for branch operations and [code index architecture](code-index-architecture.md) for how files become chunks.

## What main does today

1. **A namespace per branch.** `code.repo.add_branch` registers one code entry for each branch. Every `loom.code_chunks` row is keyed by `(org, namespace)`, so a file that is the same on two branches is stored twice. A repository is the set of entries of one org whose `repo` string is equal (`repo_members` in `server/code/domain/index/repos.py`).
2. **The trunk is computed from names.** `repo_members` sorts a repository's entries by `_trunk_rank`: `master` and `main` (`TRUNK_BRANCHES`) tie at rank 0, a name that starts with a digit is rank 1, newest numbers first, and every other name is rank 2, by name. The first entry is the trunk. Nothing is stored: `trunk_namespace` (`server/code/app/memory_links.py`) derives it on each read. A repository whose default branch is `develop` and that has a branch `2.4` has `2.4` for its trunk.
3. **Memories have two homes.** A memory about a repository is an ordinary memory row tagged `repo:<id>`, or a row whose namespace is a code namespace of the repository (a lesson saved there). `code_namespace_for` (`server/memory/app/code_link_reads.py`) maps either to the trunk's namespace, and a memory's links are made against it. A link is served only while its `inputs_hash`, which includes the trunk's namespace, equals the hash of the memory as it is.
4. **Removing an entry erases its namespace.** `code.repo.remove` erases the entry's `code_*` rows and the memories whose namespace it is (`server/code/app/index/retire.py`). Links of memories that live elsewhere stay as rows and are hidden when the trunk has changed.
5. **A store name is reserved.** `crs-` and exactly 24 lowercase hexadecimal digits (`is_store_name` in `server/core/naming.py`) is refused by the authorization gate for every request, with auth off too, and left out of org-wide reads and exports. The one exception is an erasure: a platform admin may name a store in the scope of `erasure.request` (`server/erasure/app/handlers.py`; [rolling upgrades](rolling-upgrades.md), rule 68). No build of main creates one.

## Part A: branches share chunk storage

Sharing reuses eligible chunks across branches and leaves the branch graph in its own namespace. The design keeps the pinned read path and its existing SQL. Publication must serve one indexed revision, and erasing a branch must preserve chunks another branch still names.

### Shape

| Piece                                | Holds                                                                                                                 |
| ------------------------------------ | --------------------------------------------------------------------------------------------------------------------- |
| The branch's namespace               | Its manifest, graph, grants and memories. The same namespace serves the branch when shared or pinned.                 |
| `content_store` on `loom.code_repos` | The branch's chunk read route. An empty value selects its own namespace. A store name selects the repository's store. |
| The store (`crs-<24 hex>`)           | Shared chunk payloads. The reserved-name contract limits access to Loom's internal store paths.                       |
| `loom.code_chunk_members`            | Per branch and chunk: its own `start_line`, `end_line`, `kind`, `doc_lines` and `indexed_commit`.                     |

A shared row represents a payload both branches can use. The member row carries branch-specific positions and the indexed commit. Content, lexemes, symbol IDs, description and vector may be shared when they are equivalent for both branches. An identical file can still acquire branch-specific retrieval metadata, as in the caller-context limit below. Branches keep their existing registry entries on both storage authorities.

### Adding a branch

A new branch shares by default where its access rules allow it. The caller can name a seed source with `base`. Otherwise the build uses a configured seed reference (`code.repo.set_reference`) or selects the nearest eligible sibling. The build writes shared payloads and member rows, and reconcile indexes the remaining files. A restricted branch keeps rows of its own. A shared branch can be published once every serving build can read it. The fleet check uses `machines.require_fleet`.

An upgrade leaves existing entries serving from their local rows. The first shared branch creates the store. Storage adoption and pinning preserve the repository's trunk selection and memory ownership. Background adoption of branches that already have local rows is a separate step in the series.

### Writing a chunk

One function replaces the direct insert into `code_chunks` for a shared branch:

1. It writes the member row first, then the store row, always: a new chunk, and also a chunk the store already holds, with the same key and content and a newer version. The vector comes from embedding reuse, as for any rewritten chunk.
2. A chunk that moves in the file moves its member row. A chunk that is gone tombstones its member row.
3. It does not check whether the chunk is in the store, and keeps no list of what it intends to write.

Publication requires the member and its payload to be readable together. A stopped write must resume without publishing a member that refers to a missing payload.

### Reading

One function turns a branch's chunk statement into a read of the store, limited to the branch's member rows. For a branch with rows of its own the statement is today's, unchanged. A chunk read that is not classified one way or the other fails a unit test.

### Freeing

Branch removal and periodic cleanup can free a store row once no active member names it. Cleanup coordinates with the sibling copy through a per-store lease (`pass_lease` in `server/code/app/index/entry_lock.py`). The prototype takes a time bound under that lease and checks membership before deleting older rows. The design must show that publication and ordinary writes cannot race reclamation on either authority, including Lite.

### Pin

`code.repo.pin` materializes the branch's chunks in its own namespace and clears `content_store` once the local rows are ready. Keep the shared member rows until serving readers have stopped using the old route. A shared branch refuses an outside grant or a restriction change that requires isolated rows and directs the caller to pin first. A read admitted under that grant must use the isolated route, including on a replica that has an older registry view.

### Mixed versions and rollback

Existing branches keep serving while builds N-1 and N overlap under the [rolling-upgrade rules](rolling-upgrades.md). Stop publishing shared branches before a downgrade. Pin every shared branch and verify that each branch is served from complete local rows before a build that cannot read the store begins serving. Test publication, rollback and erasure racing publication on both authorities, including the KeeperMap-backed path in [Loom Lite](loom-lite.md).

### Limits

1. Existing branches keep their local rows until background adoption is available. Removing a code namespace erases the memories it owns.
2. With `--context-callees`, caller names can differ across branches for the same chunk. The prototype shares the last writer's text. The implementation must account for that branch-dependent data when deciding what to share.
3. The prototype's reclamation bound depends on writer clocks. Correctness under concurrent writers and on the KeeperMap path remains to be demonstrated.
4. The performance check compares pinned `code.search`, `code.grep` and `code.read` p95 and vector recall at five and about twenty branches with a single-branch index, with search memo hits disabled. Report the cost of publishing a pinned commit when that path is used.

### Example

A repository `team/app` has `develop` as its remote default and one indexed entry, `code-app-develop`, on `develop`. A team note is saved in `code-app-develop` as a lesson.

1. **Upgrade.** The entry keeps its rows, its note and its links. `content_store` is empty, so nothing is read from a store and no store exists.
2. **A release branch.** `code.repo.add_branch` adds `release-2.4`. It shares: the store `crs-…` is created, the build copies the content rows `release-2.4` needs from `develop` into it, and writes the member rows. Its namespace, `code-app-release-2-4`, holds its graph, grants and memories. The trunk is still `develop`, which sorts first of the two names.
3. **A second shared branch.** `feature-x` is added the same way. Its member rows name some of the chunks `release-2.4` also names, and the store holds each of them once.
4. **Pin.** `code.repo.pin` on `release-2.4` copies its chunks into rows of `code-app-release-2-4`, switches its reads there and clears `content_store`. The namespace, graph, grants and memories are the ones it had. An outside grant can take effect once serving reads use the isolated route.
5. **Removal while another member serves.** `code.repo.remove` erases `code-app-release-2-4`: its rows, its memories and its member rows. The freeing pass then deletes store rows that no member names and keeps every row `feature-x` names. The note in `code-app-develop` is untouched.

## Part B: the next contracts

Part B is a proposal. It changes no behaviour in main and adds no code.

### A primary branch is a role, recorded

Links and repository-level memories resolve against the trunk, and the trunk follows names (point 2 above). A branch that is added or renamed can take the role without anyone choosing it.

The proposal is a repository's primary reference branch, recorded as a role:

1. Its initial value is the remote's default branch (`code.repo.remote_branches` answers `default_branch`). A name such as `main` or `master` has no special meaning.
2. An explicit operation changes the primary. Adding, renaming or retiring an entry does not appoint a different branch.
3. Links are checked against the primary's published revision and its branch-local files and symbols. A branch-scoped read checks the branch it names.
4. Retiring the primary leaves the reference unresolved until a replacement is chosen and relinked. The current backfill wakes when a namespace appears. Retiring a namespace can hide old links without triggering that backfill (`server/memory/workers/code_links.py`).
5. Seed selection is independent of the primary reference. Each new branch uses an eligible sibling or an explicitly selected seed source.

### Where repository-level memories live

A team memory written into a branch namespace shares that namespace's lifetime. Memories with a repository tag can also live in an ordinary memory namespace. The proposal asks where to keep team memories that should outlive a branch.

| Option                                                                  | What it changes                                                                                                                                                                                                                         |
| ----------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Guard removal where a branch owns team memories                         | The operation makes the erasure explicit or refuses retirement while the memories are needed. Reassigning the primary changes the link target. Memory ownership stays with the original namespace.                                      |
| An ordinary memory namespace for the repository, outliving every branch | The memories have the ordinary gates and no dependence on a branch. Links are made for memories tagged `repo:<id>`, which `code_namespace_for` already accepts, against the primary. Existing memories stay where they are until moved. |

A `crs-` namespace is not a candidate. The gate refuses every request that reads or writes one (a platform admin's `erasure.request` may name one, to erase it), `refuse_unwritable_name` (`server/identity/app/namespace.py`) refuses to write one, the link worker selects memories only from code namespaces and `repo:` tags, and org-wide reads leave the form out.

### Moving authored memories

If memories are ever moved from a branch's namespace to a repository home, the move is a procedure with checks, not one write that switches a pointer. A copy at revision 7 in the new home, a delete of the memory in the source before the switch, and an idempotent retry of the switch publish revision 7 again: the deleted memory comes back. The move therefore:

1. Copies the memories and catches up writes and tombstones through a cutover boundary.
2. Checks before switching that the destination preserves the intended readers and that its links are ready.
3. Switches serving readers to the verified destination and retires the source after it is safe to do so.

A compare-and-set can publish the selected route once those conditions hold. The memory, link and registry stores keep their own write boundaries.

### Example

A repository `team/app` records `develop` as its primary. A repository-level memory, "migrations are reviewed by the platform team", lives in the repository's memory namespace under the second option. A branch-specific memory lives in `code-app-release-2-4`. The maintainer changes the primary to `release-2.4`, after it is indexed, and removes `develop`.

1. The primary is `release-2.4`, by the explicit change. The removal of `develop` does not choose a successor.
2. The repository-level memory stays readable: its namespace does not belong to a branch. Its links are made again against `release-2.4` by the explicit relink.
3. The branch-specific memory keeps its namespace and its lifecycle: it is erased with `code-app-release-2-4` and not before.

## Open questions

1. Should background adoption of existing indexes ship with shared storage or in a follow-up in the series? Adoption fills the store and member rows while the entry keeps serving, then each branch switches its own read route.
2. Should repository-level memories have an ordinary namespace that outlives every branch? What retirement behavior should protect team memories that already live in branch namespaces?

## Source entry points

| Path                                                                            | Holds                                                                |
| ------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| `server/code/domain/index/repos.py`                                             | `TRUNK_BRANCHES`, `_trunk_rank`, `repo_members`.                     |
| `server/code/app/memory_links.py`, `server/code/app/repo_scope.py`              | `trunk_namespace`, `trunk_namespace_of`.                             |
| `server/memory/app/code_link_reads.py`, `server/memory/app/code_links.py`       | `code_namespace_for`, `inputs_hash`; link making and `_sort_out`.    |
| `server/memory/workers/code_links.py`, `server/memory/app/code_link_cursors.py` | When a relink starts.                                                |
| `server/code/app/repo_admin.py`, `server/code/app/index/retire.py`              | `code.repo.add_branch`, `code.repo.remove`, the erasure of an entry. |
| `server/core/naming.py`, `server/auth/authz.py`                                 | The reserved `crs-` form and the gate that refuses it.               |
| `server/code/app/index/entry_lock.py`                                           | `pass_lease`, the lease the freeing pass and the copy take.          |

## Invariants

1. Each indexed branch keeps its namespace, memories, grants and graph when its storage changes.
2. No answer mixes commits.
3. A chunk row a member names is never deleted.
4. A branch with a grant outside the org's read rule never reads shared rows.
5. No memory is written to a `crs-` namespace.
6. A move of memories is never one write.
