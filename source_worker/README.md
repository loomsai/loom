# MCP source worker

The companion runs outside the Loom service. It executes approved reads through
remote Streamable HTTP MCP servers. It accepts anonymous connections and
preissued bearer tokens bound to an approved resource audience and origin. It
does not run local server commands or infer read operations from tool
descriptions, and it acquires and refreshes a token only through
[a profile's reviewed authorization block](#a-persons-own-authorization).
Resources and operator-approved
tool mappings use the same size, request, schema and deadline bounds.

The worker package contains no Loom server, database client or indexing code.
Loom integration, refresh and publication are separate from this package.

## Three ways to run the package

- **The companion** (`loom-source-worker`): a process that holds upstream
  credentials and serves live reads, access checks and enrollment to the Loom
  service. The sections from here to Docker Compose describe it.
- **The sync worker** (`loom-source-sync`): a process an operator runs for a
  shared namespace. It syncs the document sources assigned to a service account
  into Loom over HTTPS, and listens to nothing.
  [Running the sync worker](#running-the-sync-worker) describes it.
- **Beside an account host** (`loom_source_worker.host.run_once`): a call the
  host's job makes. It syncs the document sources assigned to the host identity
  into Loom through two functions of the host's tool channel, `call_tool` and
  `list_tools`. It holds no credential, opens no listener and reads none of the
  configuration below. The
  [guide](../docs/guides/document-worker-beside-a-host.md) has the setup, and
  the [boundary page](../docs/architecture/mcp-source-worker-boundary.md#the-host-backend)
  the contract of the two functions.

## Running the companion

Run `loom-source-worker`, or build the image from the repository root with
`docker build -f source_worker/Dockerfile .`. The worker serves a private Unix
socket. Put a TLS proxy in front of that socket and limit it to the authorized
Loom service. Disable proxy access, header, body and trace logging and response
caching. Forward only `POST /v1/live`, `POST /v1/check-access`,
`POST /v1/list`, `POST /v1/capabilities` and `POST /v1/watch`, with enrollment on
`POST /v1/enroll`, and for a worker whose
profile has an [authorization block](#a-persons-own-authorization)
`POST /v1/authorize/start`, `POST /v1/authorize/finish` and
`POST /v1/authorize/revoke`; the bundled `proxy.conf` forwards all nine, and a
worker that does not serve one answers `404` itself. No read, listing, capabilities or
authorization route accepts a query string or request body; the enrollment route accepts no query string and
only the body `{}` as `application/json`, and the [watch](#watching) route no query
string and a JSON array of ids as `application/json`. The worker verifies an issuer-pinned,
short-lived Ed25519 grant in the authorization header, scoped to the worker, operation,
requester, connection and tenant, and to the selected resource for a read or to
the query and cursor for a [listing](#listing-and-search). Do not forward this
grant to an upstream server.

Mount these files and directories in the worker:

- `/etc/loom-source-worker/config.json`: identity, issuer, profiles and limits.
- `/etc/loom-source-worker/grant-verifier.pem`: public key used to verify
  grants.
- `/etc/loom-source-worker/vault-ca.pem`: credential service CA roots, read
  only when `vault.custom_ca` is `true`; otherwise the bundled public CA set
  applies.
- `/run/loom-source-worker/credentials/vault-token`: credential service token.
- `/run/loom-source-worker/credentials/enrollment-key.pem`: the Ed25519 private
  key, in unencrypted PKCS #8 PEM, that signs enrollment statements, read only
  when `enrollment` is `true`.
- `/run/loom-source-worker/credentials/state-key`: 32 to 4,096 bytes, used as
  they are, read only when a profile has an
  [authorization block](#a-persons-own-authorization).
- `/run/loom-source-worker/credentials/<client_secret_file>`: the client secret
  a profile's authorization block names, as visible ASCII of at most 8,192
  characters with one trailing newline removed.
- `/run/loom-source-worker/socket`: directory mounted by the worker and proxy.

Run the proxy and worker under the same numeric UID, `10001` in the image. The
worker requires an owned `0700` directory and creates the socket with mode
`0600`. Share only the socket directory with the proxy. Keep the credential
mount out of the proxy and Loom containers. The Vault token file must be a
regular file owned by root or the worker UID, with mode `0400` or `0440` and
readable by the worker, and so must the enrollment key, the state key and each
client secret. Give that token read access only to its dedicated KV v2
connection prefix; a worker with an authorization block needs the
[capabilities listed there](#a-persons-own-authorization). Store each record under
the worker UUID and opaque connection UUID; the record binds the owner,
organization, profile and generation to that connection. The generation must
match the current secret version. Rotate or revoke at the credential backend; do
not copy the credential into a Loom registration or task. Limit egress to the
approved credential, DNS and upstream endpoints. The worker reads the connection
record from the credential backend when a read starts, rechecks it before each
upstream HTTP request (and again after the first one resolves the endpoint
name), around each MCP operation and after a read that did not time out, so size
the backend's rate limits by upstream requests per read rather than by reads.

The required configuration fields are `transport` (`tls_proxy_unix`),
`worker_id`, `issuer`, `vault`, `read_limits` and `profiles`. A profile names
the permitted organizations, optional HTTPS citation origins and the approved
client configuration. Write `vault.origin` and each `link_origins` entry exactly
as `https://host[:port]`: a lowercase host, no default `:443`, and no trailing
slash, path, query or userinfo. A mapped read must return the exact selected
identity. Keep the signer and worker profile digest in agreement. Any account,
profile, selection or authority change requires a current grant. An access check
returns a content digest and fetch time without the body.

`enrollment` (default `false`) serves `POST /v1/enroll`. Generate the enrollment
key for this worker alone: startup refuses one whose public key is the grant
verifier. Give Loom only its public half, as the worker's enrollment verifier.

`read_limits` sets `concurrent` (1 to 256 reads), `concurrent_per_org` (1 to
`concurrent`), `timeout_seconds` (at most 30), `content_bytes` (1 to
4,000,000) and `watch_sessions` (0 to 256, default 32: the upstream sessions kept
open for [watching](#watching), where 0 turns watching off). A document's text is capped by the smaller of `content_bytes` and
the profile's `max_content_bytes`, and each text string in a reply by
`data_policy.max_string_bytes` (at most 1,000,000); a larger one, or an empty
document, returns `unsupported`. Text over 1,000,000 bytes therefore arrives
only as a `resources/read` reply split into several parts. Loom's selection
proof for setting up a worker source runs two access checks at once, so a worker
that serves setup needs `concurrent` and `concurrent_per_org` of at least 2, and
more to leave room for the org's live reads; below that, every proof of two or
more resources answers `overloaded`. Loom's sync of stored copies sends at once
up to the product of `knowledge_source_worker_turn_concurrency` and
`knowledge_source_worker_copy_concurrency` requests (default 1). Before raising
either setting, give each worker that serves copies a `concurrent_per_org` of at
least that product plus room for the org's live reads and setup, and twice the
product where a manual `loom knowledge sync` runs beside Loom's background sync;
below that, live reads and sync turns answer `overloaded`.

Read slots stay occupied until the worker sends the response, the deadline
expires, or the request disconnects. Startup rejects configurations where
`concurrent × content_bytes` exceeds 8 MiB, or `concurrent × max_wire_bytes`
for any profile exceeds 16 MiB. These limits account for admitted document
and wire bytes. They do not measure process memory or qualify infrastructure
buffering. Set smaller limits for the intended MCP server and deployment.

A grant is reusable until its expiry for the same read, within the worker's
capacity limits. It never authorizes a stored write. The issuer must check
selection and requester authority before issuing it and before delivering a
result. The worker rechecks its connection during the read and before reply.

## Resource profile and credential example

The names and IDs below are synthetic. Use the service's approved HTTPS endpoint
and the audience for which its token was issued. Every address the endpoint
resolves to must be globally routable; the worker refuses an endpoint with any
other address, such as a private, loopback or multicast one. The stored audience
must exactly match `bearer_audience`, including any path. The configured
audience and endpoint must have the same HTTPS origin. Neither may have
userinfo, a query, a fragment, `%`, `\`, whitespace, a `.` or `..` path segment
or port 0, and the audience must also be ASCII: write an internationalized host
in its `xn--` form. For an anonymous profile, omit `bearer_audience` and use an
`anonymous` record without a token, audience or expiration.

Save the worker configuration as `config.json`:

```json
{
  "transport": "tls_proxy_unix",
  "worker_id": "83d061b4-2542-4db7-adc0-4b81b3280c08",
  "issuer": "source-grants",
  "vault": { "origin": "https://vault.example:8200", "mount": "worker-connections" },
  "read_limits": {
    "concurrent": 8,
    "concurrent_per_org": 2,
    "timeout_seconds": 20,
    "content_bytes": 100000
  },
  "profiles": [
    {
      "organizations": ["tenant"],
      "link_origins": ["https://docs.example"],
      "config": {
        "endpoint": "https://mcp.example/rpc",
        "bearer_audience": "https://mcp.example/rpc",
        "limits": { "max_wire_bytes": 2000000 }
      }
    }
  ]
}
```

`vault` also takes `timeout_seconds`, the deadline for one whole credential
lookup (default 3, at most 10), and `custom_ca`, which switches the credential
service TLS roots from the bundled public CA set (certifi) to `vault-ca.pem`
(default `false`). The worker does not read the image's or host's system trust
store.

A profile's `config` may set these `limits` up to the ceiling shown, each with
its default first:

- `timeout_seconds` (30, 30) and `request_seconds` (10, 30): the MCP session
  and each upstream request. A read never runs longer than
  `read_limits.timeout_seconds` or its grant.
- `max_pages` (8, 32): `tools/list` discovery pages.
- `max_results` (100, 1000): tools in discovery, per page and in total,
  content parts of a `resources/read` reply, and the rows of one
  [listing or search](#listing-and-search) page.
- `max_content_bytes` (1,000,000, 4,000,000): the document text.
- `max_wire_bytes` (4,000,000, 16,000,000): all upstream response bytes in one
  read. At the default, the 16 MiB budget above allows at most four concurrent
  reads.
- `max_requests` (64, 256): upstream HTTP requests per read, not counting the
  closing `DELETE`.

`data_policy` caps the parser: `max_nodes` (4096), `max_depth` (16),
`max_items` (1000) and `max_string_bytes` (1,000,000), each also its ceiling.

A profile without `read` reads the selected resource with `resources/read`. Its
identity must be written exactly as pydantic's `AnyUrl` serializes it under the
WHATWG URL standard, which is the form the MCP SDK sends, and must not carry
userinfo; any other spelling returns `unsupported` without sending
`resources/read`. For example, `urn:example:doc`, `file:///path`,
`https://host/doc` and `mcp://Host:443/doc` are read as written, while
`https://Host/doc`, `https://host:443/doc`, `https://host`, `file:/path` and
`mcp://host/a b` are refused.

A profile with `read` calls one approved tool instead. Replace the profile's
`config` above with this one to read through a `read_document` tool:

```json
{
  "endpoint": "https://mcp.example/rpc",
  "bearer_audience": "https://mcp.example/rpc",
  "limits": { "max_wire_bytes": 2000000 },
  "read": {
    "name": "read_document",
    "argument_name": "id",
    "input_schema": {
      "type": "object",
      "properties": { "id": { "type": "string" } },
      "required": ["id"],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "id": { "type": "string" },
        "title": { "type": "string" },
        "text": { "type": "string" },
        "uri": { "type": "string" }
      },
      "required": ["id", "title", "text", "uri"],
      "additionalProperties": false
    }
  }
}
```

`read` requires these fields:

- `name`: the tool to call.
- `argument_name`: the argument that carries the selected resource ID.
- `input_schema` and `output_schema`: JSON Schemas whose top-level type is
  `object`. The tool's `inputSchema` and `outputSchema` in `tools/list` must
  equal them exactly, or the read is refused. The root may name its dialect
  with a `$schema` of exactly `https://json-schema.org/draft/2020-12/schema` or
  `http://json-schema.org/draft-07/schema#`; validation always uses Draft
  2020-12. A schema node may use only these keywords; any other keyword, such as
  `pattern` or `deprecated`, is refused:
  - `type`: one type, or a list of one type and `"null"`.
  - The keywords for that type: `properties`, `required`,
    `additionalProperties` (a boolean or a schema), `minProperties` and
    `maxProperties` for `object`; `items`, `minItems` and `maxItems` for
    `array`; `minLength`, `maxLength` and the `format` annotation (not
    asserted) for `string`; `minimum`, `maximum`, `exclusiveMinimum` and
    `exclusiveMaximum` for `integer` and `number`.
  - `enum` with at most 32 values, and `const`.
  - The annotations `title`, `description`, `default` and `examples`.
  - `anyOf` with exactly two branches, one of them exactly `{"type": "null"}`,
    and no `type` beside it.
  - `$ref` to `#/$defs/<name>`, with only annotations beside it. A reference
    cycle is refused.
  - `$defs`, only at the root, where it may sit beside any of the above.

  `properties` and `$defs` each hold at most 64 entries.

The optional fields are:

- `fixed_arguments`: constant arguments sent with every call.
- `result_format`: `structured` (default) reads `structuredContent`;
  `json_text` parses the single text block as JSON.
- `document_path`: the path to the document object in the result, default `[]`.
- `id_path`, `title_path`, `text_path`, `uri_path`: paths within that object,
  defaulting to `["id"]`, `["title"]`, `["text"]` and `["uri"]`. The title
  and URI paths are optional: a `null` path, or a last key that is absent,
  `null` or empty, uses the ID. The text path cannot be `null`. A returned URI
  with userinfo answers `unsupported`.
- `revision_path`: the optional path to a revision string, default `null`; an
  absent, `null` or empty revision counts as none.
- `require_output_schema`: default `true`; set `false` only for a tool that
  advertises no `outputSchema`.
- `fields`: a field profile, which names the fields of the document object that
  may leave the worker and how the kept ones are redacted first. Every path the
  mapping reads must lie inside `keep`, and no redaction lies at, above or inside
  the ID path or the revision path. With it, `text_path` may be `[]`: the text is then the
  profiled object, one `path: value` line per kept value. A search row is not
  read through it, so a profile with one answers each search row's ID as its
  title. The
  [field profiles](../docs/architecture/mcp-source-worker.md#field-profiles)
  section has the format:

  ```json
  {
    "keep": ["id", "title", "uri", "status", "contact.email"],
    "redact": { "contact.email": "domain" }
  }
  ```

The value at `id_path` must equal the selected resource ID.

Use the installed worker version to compute each profile digest. A digest covers
the parsed defaults as well as the profile's tenant and link settings. Run this
offline with the intended configuration; it does not read the token.

```sh
python - <<'PYTHON'
from pathlib import Path
from loom_source_worker.main import profile_digests

print(profile_digests(Path("config.json").read_bytes()))
PYTHON
```

A routes file may state each profile's field profile beside its digest, for an
administrator to read when approving it. `profile_fields` gives, for each
profile in order, the `keep` paths and the `redact` lines (`<path>: <form>`) of
its read mapping's field profile, or `None` for a profile without one. Printed
as JSON, each entry is the `fields` value of that profile's routes entry:

```sh
python - <<'PYTHON'
import json
from pathlib import Path
from loom_source_worker.main import profile_fields

print(json.dumps(profile_fields(Path("config.json").read_bytes()), indent=2))
PYTHON
```

Because a digest covers a profile's parsed defaults, a worker version that adds
a profile field or changes a profile default can change a profile's digest, and
records and grants bound to the old digest are refused as `denied`. Before
switching versions, compute each digest with the new version; for each profile
whose digest changed, rewrite its records at their existing paths with the new
`profile_digest` and the next `generation`, and have the issuer sign grants with
the new digest and generation; then switch the worker. Reads of a rewritten
record are refused until the new version is serving, so make the switch straight
after the rewrite.

For a first secret version, write this record under
`83d061b4-2542-4db7-adc0-4b81b3280c08/507d2572-b7e0-4a8c-8b87-195dd473ca29`
in the `worker-connections` KV v2 mount. Replace the two uppercase placeholders
and set `expires_at` to the issued token's actual Unix expiration in seconds.
When writing through the KV v2 API, send this record as its `data` object.
Production tokens belong in the secret store; keep them out of commands,
configuration and logs. The record's generation must match Vault's version.

```json
{
  "binding": {
    "worker_id": "83d061b4-2542-4db7-adc0-4b81b3280c08",
    "org": "tenant",
    "owner": "alice",
    "connection_id": "507d2572-b7e0-4a8c-8b87-195dd473ca29",
    "generation": 1,
    "profile_digest": "PROFILE_DIGEST"
  },
  "state": "active",
  "auth": "bearer",
  "audience": "https://mcp.example/rpc",
  "token": "UPSTREAM_TOKEN",
  "expires_at": 2000000000
}
```

A record may also set `resource_realm`: a name, 1 to 255 visible ASCII
characters, for the upstream tenant or workspace its account reads, such as a
workspace ID, or one constant for a single-tenant service. Loom lets a team
reader read a source only through an account whose realm equals the owner's, so
give two records the same realm only when one resource ID names the same
upstream object for both accounts. The realm is the operator's claim; the worker
does not check it upstream. A record without the field declares no realm, and a
record whose realm has any other length or character answers `unavailable`.

Each team reader needs a record of their own: their own upstream token, their
canonical sign-in subject as `owner`, the owner's worker and profile, and the
realm of the owner's record, under a connection ID of its own for that
collection. The worker serves a reader's read only from a record whose `owner`
is that reader, never from the owner's. The reader enrolls it with
`knowledge.source.worker_enroll` and links it to the source with
`knowledge.source.worker_link` ([team
sources](../docs/architecture/mcp-source-worker-boundary.md#team-sources)).
Revoking the record stops that reader's reads.

Loom keeps the realm digest an account was first enrolled with, or its lack of
one, and refuses as `denied` an enrollment of the same connection ID that
attests another. To add, change or remove a realm, write a record under a new
`connection_id` and enroll that connection. A worker source stays bound to the
connection it was registered on, so register each source of the old connection
again on the new one under another name: registration answers `name_taken` for a
name an active source holds, and a removed worker source keeps its name. Then
remove the old source, which retires its copies, and revoke the old record.

Upgrade every worker replica before writing a realm into any record: a worker
build that does not know `resource_realm` answers `unavailable` for every read
and enrollment of a record that carries it. A rollback to such a build stops
every source on those connections the same way. Before rolling back, either move
each of them to a new connection ID whose record has no realm and register its
sources again there under other names, as above, or accept that they stop. The
[rolling-upgrade rules](../docs/architecture/rolling-upgrades.md) hold this as
rule 90.

Use the same profile digest in this grant payload. The issuer must derive each
field from current authority and selection, and use a fresh request UUID.

```json
{
  "version": 1,
  "request_id": "63f8514d-7bcd-4144-b43e-78785d04b08b",
  "operation": "live",
  "binding": {
    "worker_id": "83d061b4-2542-4db7-adc0-4b81b3280c08",
    "org": "tenant",
    "namespace": "collection",
    "source_id": "d07561a2-791b-4fef-a5f2-8bdaf903000a",
    "selection_generation": 1,
    "requester": "alice",
    "connection_id": "507d2572-b7e0-4a8c-8b87-195dd473ca29",
    "connection_generation": 1,
    "profile_digest": "PROFILE_DIGEST",
    "resource_id": "urn:example:document:one"
  }
}
```

Load the payload with `loom_source_worker.protocol.ReadGrant.model_validate_json`
and sign it with `issue_read_grant(grant, issuer="source-grants", key=signing_key,
lifetime_seconds=10)` on the issuer. Mount only the corresponding public key
in the worker. Send the resulting grant as the authorization bearer on the
matching route. For `/v1/check-access`, use operation `check_access`.
The worker accepts a grant whose issue time is up to 2 seconds ahead of its own
clock and refuses one at its expiry with no leeway, so keep the issuer and
worker clocks synchronized.

## Listing and search

`POST /v1/list` answers one page of what an account sees upstream: the id and
the title of each resource, and nothing else of the upstream's reply. The worker
keeps no page, cursor or query after it answers. The grant names one of two
operations:

- `list` sends one `resources/list`. It needs a server that advertises
  resources and a profile without `read`: a listed id is the id a read takes,
  and a mapped read takes no resource URI. An id is the URI exactly as the
  server spelled it; the title is the row's `title`, else its `name`.
- `search` calls the one tool the profile's `search` mapping names, with the
  grant's query. A profile without the mapping answers `unsupported`.

Add `search` to a profile's `config` to search through a `search_documents`
tool:

```json
{
  "endpoint": "https://mcp.example/rpc",
  "bearer_audience": "https://mcp.example/rpc",
  "limits": { "max_wire_bytes": 2000000 },
  "search": {
    "name": "search_documents",
    "argument_name": "query",
    "input_schema": {
      "type": "object",
      "properties": {
        "query": { "type": "string" },
        "cursor": { "type": "string" }
      },
      "required": ["query"],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "results": { "type": "array", "items": { "type": "object" } },
        "next_cursor": { "type": ["string", "null"] }
      },
      "required": ["results"]
    },
    "items_path": ["results"],
    "cursor_argument": "cursor",
    "next_cursor_path": ["next_cursor"]
  }
}
```

`search` requires `name`, `argument_name`, `input_schema` and `output_schema`,
under the rules of `read`, and `items_path`: the path of the result list inside
the tool's result, of 1 to 8 keys. The input schema must declare `argument_name`
as a string property, and every property it requires must be that argument or a
fixed argument. The optional fields are:

- `fixed_arguments`, `result_format` and `require_output_schema`, as for `read`.
- `id_path` and `title_path`: paths inside one item of the list, defaulting to
  `["id"]` and `["title"]`. A `null` title path, or a title that is absent, uses
  the id.
- `cursor_argument` and `next_cursor_path`, given together or not at all: the
  string argument that carries a cursor, which the input schema must not
  require, and the path of the next page's cursor inside the result. A search
  without them answers one page and is never `complete`.

A profile with an invalid mapping stops the worker with
`invalid worker configuration`. A profile's digest covers its mapping with every
default. A profile without `search` has the digest it has under a worker version
that knows no mapping, so its records, approvals and accounts stay as they are.

**Upgrade order.** Upgrade every worker replica before adding `search` to any
profile: a worker build that knows no mapping refuses to start on a
configuration that holds one. Before rolling back to such a build, remove the
mappings.

The grant binds the account and carries the query and the cursor; it names no
source, selection or resource:

```json
{
  "version": 1,
  "request_id": "0b9f6a0e-2a3f-4c50-9b0e-6d1f5f0e9a11",
  "operation": "search",
  "binding": {
    "worker_id": "83d061b4-2542-4db7-adc0-4b81b3280c08",
    "org": "tenant",
    "namespace": "collection",
    "requester": "alice",
    "connection_id": "507d2572-b7e0-4a8c-8b87-195dd473ca29",
    "connection_generation": 1,
    "profile_digest": "PROFILE_DIGEST"
  },
  "query": "quarterly plan",
  "cursor": null
}
```

Load it with `loom_source_worker.protocol.AccountGrant.model_validate_json` and
sign it with `issue_account_grant`, which takes the arguments of
`issue_read_grant`: the same issuer key, audience and lifetime. `query` is empty
for `list` and not empty for `search`, at most 4,000 UTF-8 bytes; `cursor` is
`null` or the `next_cursor` of the previous answer for the same query, 1 to
2,048 bytes; neither holds a control character. A grant whose signed form is
over 24,576 bytes is refused whole, which worst-case escaping of a query and a
cursor at their bounds can reach. A read grant is `denied` on this route and a
listing grant is `denied` on the read routes.

The answer is one upstream page:

```json
{
  "status": "ok",
  "request_id": "0b9f6a0e-2a3f-4c50-9b0e-6d1f5f0e9a11",
  "items": [{ "id": "doc-17", "title": "Quarterly plan" }],
  "next_cursor": null,
  "complete": true
}
```

- A page holds at most the profile's `max_results` items; a longer one answers
  `unsupported`.
- A row whose id no selection could name is left out, and the others stay: an id
  that is not a string, is blank, is over 2,048 bytes or holds a control
  character, a search item that is not an object or has no id, and a listed URI
  a read would refuse (a spelling `AnyUrl` changes, or userinfo).
- A title that is not a string, is empty, is over 2,048 bytes or holds a control
  character is replaced by the id.
- `complete` is `true` when the upstream named no next cursor and no row of this
  page was left out. It describes this page only, and is never `true` for a
  search whose mapping has no cursor.
- A next cursor over 2,048 bytes, or equal to the cursor that was sent, answers
  `unsupported`.

The worker resolves the account's record and credential as a read does, takes
one read slot, and checks the record again before each upstream request and
after the call. It sends `initialize`, then `resources/list`, or tool discovery
and the one mapped tool; nothing the upstream returns selects another call. A
query or cursor that contains the account's token is `denied`, and a page whose
id, title or next cursor contains it is `unsupported`.

## Capabilities

`POST /v1/capabilities` answers what the server behind an account supports under
the account's profile. The grant is a listing grant whose `operation` is
`capabilities`, with an empty `query` and a `null` `cursor`; a `list` or `search`
grant is `denied` on this route, and this grant is `denied` on `POST /v1/list`.
The answer is eight words:

```json
{
  "status": "ok",
  "request_id": "0b9f6a0e-2a3f-4c50-9b0e-6d1f5f0e9a11",
  "capabilities": {
    "listing": "supported",
    "search": "unsupported",
    "revisions": "unsupported",
    "removal_evidence": "unsupported",
    "subscriptions": "supported",
    "list_changes": "unsupported",
    "complete_enumeration": "unknown",
    "document_permissions": "unsupported"
  }
}
```

- `listing` is `supported` when the server advertises resources and the profile
  has no `read` mapping, which is when `list` answers a page.
- `search` is `supported` when the profile has a `search` mapping and the
  server's tool list holds that tool with the mapping's schemas.
- `revisions` is `supported` when the profile's `read` mapping has a
  `revision_path`.
- `subscriptions` and `list_changes` are `supported` when `listing` is and the
  server advertises `resources.subscribe` or `resources.listChanged`.
- `complete_enumeration` is `unknown` when `listing` is `supported` and
  `unsupported` otherwise: a server's pages are no proof of everything an account
  holds.
- `removal_evidence` and `document_permissions` are always `unsupported`.

The worker resolves the account's record and credential as a read does and takes
one read slot. It sends `initialize`, and `tools/list` when the profile has a
`read` mapping, or a `search` mapping on a server that advertises tools. It sends
no `resources/list`, reads no resource and calls no tool. It reads no tool
description, annotation or hint: a tool counts when its name and schemas equal the
mapping, and a listed tool past the profile's data bounds counts as not listed, as
a search refuses it. A `read` tool that is absent or differs answers `unsupported`
for the call, as it does for a read; a `search` tool that is absent or differs
answers `search: "unsupported"`, as does a server that advertises no tools when
the profile has no `read` mapping. The worker keeps nothing of the answer, so two
calls ask the server twice.

## Watching

`POST /v1/watch` names the resources of one source to watch and answers, in the
same call, which of them the server said changed since the source's last call.
The worker subscribes to each resource on one upstream session a connection and
remembers the addresses the server notifies. A notice is a hint to read a
resource early: the worker reads nothing for it, confirms no access and writes
nothing, and the source's interval refresh stays what keeps a copy current.

**The grant.** It is signed by the issuer key of a read grant, for the same
audience and at most 30 seconds. Its `grant` holds `version` (1), `request_id`,
`operation` (`watch`), `binding` (the account binding of a
[listing](#listing-and-search) grant), `source_id`, `selection_generation` (1 or
more), `lease_seconds` (1 to 3,600) and `ids_sha256` (64 lowercase hexadecimal
digits). The source id and the selection generation are Loom's own keys: the
worker cannot check them and only keeps what it remembers apart by them. The
lease is how long the worker goes on watching for the source after the call, not
the grant's life. A read, listing or capabilities grant is `denied` on this
route, and this grant on every other.

**The body.** This is the one route whose body carries data: a JSON array of 1
to 240 distinct ids as `application/json`, each 1 to 2,048 UTF-8 bytes with no
control character, in 2 to 524,288 bytes, read within 5 seconds. `ids_sha256` is
the SHA-256 of the body's bytes as sent; the worker normalizes nothing. A body
past a bound, of another shape or with another digest answers `400 invalid` and
changes nothing: no id of it is watched and nothing remembered is forgotten. An
id that contains the connection's bearer token is `denied`, as a read's is.

**The answer.**

```json
{
  "status": "ok",
  "request_id": "0b9f6a0e-2a3f-4c50-9b0e-6d1f5f0e9a11",
  "watching": true,
  "resumed": true,
  "changed": ["urn:example:handbook"],
  "list_changed": false
}
```

- `watching` is `false`, with the other three fields `false` or empty, when
  `watch_sessions` is 0, when the profile has a `read` mapping (a subscription
  names a resource address, and such a profile's ids are not addresses), when the
  server did not advertise `resources.subscribe`, and when the server names no
  session or answers the notification stream's `GET` with `405`. For a server
  that advertised no subscriptions, named no session or refused the stream, the
  worker closes the session it opened and asks no server of that profile again
  for an hour.
- `resumed` is `true` when this worker process was already watching the source
  under the same selection generation before the call. It is `false` for the call
  that starts the watch: the source's first call, the first after its lease
  passed, after another selection generation, after its session ended, after a
  restart, or on another replica. Such a call could have heard nothing, so its
  empty `changed` is no hint and never means that nothing changed. An id a body
  adds is watched from that call on, whatever `resumed` says.
- `changed` lists the ids of this body, in the body's order, that the server
  named in a resource-updated notification since the source's last answered call.
  The source then forgets them. An address counts only when it equals an id; a
  sub-resource's address, and one no source holds, is dropped.
- `list_changed` is `true` when the server sent a resource-list-changed
  notification since the source's last answered call. The worker lists nothing
  for it.

**The session.** The worker keeps one session a connection, opened with the
credential a read resolves, for up to 8 sources. A call for a ninth source, or
for a connection past `watch_sessions`, answers `overloaded` and changes
nothing. One call, in order:

1. Ends the sources of the session whose lease has passed, and starts the
   caller's source again when its selection generation changed.
2. Subscribes each id of the body that is not subscribed
   (`resources/subscribe`), then withdraws each subscription no source holds
   (`resources/unsubscribe`), one request at a time. An id that is not a
   resource address a read would send is left unsubscribed. The server's error
   reply to one subscribe leaves that id unsubscribed, to be tried at the
   source's next call, and the session open.
3. Answers what the source remembers.

The call holds one read slot while it runs; the session it leaves open holds
none. Its deadline is the smaller of `timeout_seconds` and the grant's remaining
life. A call past its deadline stops between two requests, or before it answers,
and answers `timeout`: it keeps what it subscribed and what its source
remembers, and the source's next call subscribes the rest. A request in
flight at the deadline runs to its own `request_seconds`, and the call does not
end when Loom disconnects, because the session is shared by every source of the
connection.

The only requests a watching session sends are `initialize`, `ping`,
`resources/subscribe` and `resources/unsubscribe`, beside the notification that
follows `initialize`, the `GET` that opens the notification stream and the
closing `DELETE`, all under the address check, header allowlist and record check
of a read. The transport refuses any other request before it is sent, so a
watching session calls no tool and reads no resource. It may send 4,096 HTTP
requests and receive the profile's `max_wire_bytes` in its whole life; past
either it ends.

Every 30 seconds the worker ends the sources whose lease has passed, withdraws
the subscriptions no source holds and sends `ping`. A keep-alive starts no
withdrawal and no `ping` on a session after 30 seconds: the withdrawals that
are left, and the `ping`, wait for the next one, so a slow server holds every
session's next keep-alive back by 30 seconds and its requests in flight at
most. A session ends, with everything it remembered:

- when no source is left;
- when the connection's record no longer passes the check a read makes: the
  record is read before every upstream request, so a revoked, replaced or
  expired record ends the session at the next keep-alive at the latest;
- when a call arrives under another connection generation;
- when `POST /v1/authorize/revoke` names the connection: the session is closed
  before the revocation reads the credential, whatever kind the record is;
- when the server refuses the notification stream;
- on any failure of the session, such as a transport failure, a spent budget or
  the upstream's `401`;
- 3,600 seconds after it opened, whatever its leases;
- when the worker stops.

The next call for the connection then opens a new session and answers
`resumed: false`. A call whose request fails on a session an earlier call
opened ends that session and starts over on one opened with the credential the
call itself resolved: a token the connection has since replaced costs a late
hint, not a `reconnect`. A failure on the call's own session is the call's
answer. A call whose binding differs from the session's in anything
but the connection generation, such as another namespace, is `denied` while
that session lives.

**Sizing.** Everything a watch keeps is memory of one worker process and is
lost at a restart, which costs a late hint and nothing else.

- Memory: a source holds its ids, so the sources of all sessions hold at most
  `watch_sessions` × 8 × 524,288 bytes of ids, 128 MiB at the default, and the
  sessions' subscription sets at most as much again. Lower `watch_sessions` to
  lower it.
- Upstream: each replica opens its own session for a connection it is asked to
  watch, so a server sees at most `watch_sessions` sessions a replica.
- Credential backend: each keep-alive reads the connection's record three times
  a session, around its `ping`, and each subscribe and unsubscribe request does
  the same.
- Replicas: with several worker replicas behind one address, a notice reaches
  the replica that holds the session, and the next call may reach another. A
  hint can then be late or lost, and `resumed` says whether the answering
  replica was watching.
- Proxy: the bundled `proxy.conf` has an exact location for the route that
  requires a content length, passes a body of at most 524,288 bytes and passes
  the `Authorization`, `Content-Type` and `Content-Length` headers alone. A proxy
  or a worker build without the route answers `404`.

## Enrollment

Enrollment lets Loom link an account to a record the operator wrote, without the
credential leaving the worker. Loom sends `POST /v1/enroll` with the body `{}`
as `application/json` and a grant signed by the same issuer key as read grants.
Its claims are `iss` (the configured `issuer`), `aud`
(`urn:loom:source-worker:<worker_id>:enrollment`), `iat`, `exp` (at most 30
seconds later), `operation` (`enroll`) and `binding`: `org`, `requester`,
`worker_id`, `profile_digest`, `nonce`, `connection_id` and `generation`. The
worker refuses the grant unless it reads that connection's record, as for a
read, with that owner, organization, profile digest and generation, a profile
that admits the organization and a credential that suits the profile.

It then answers `200` with `{"statement": "<token>"}`: a token signed with the
enrollment key whose claims are `iss` (`urn:loom:source-worker:<worker_id>`),
the same `aud`, the grant's own `iat` and `exp`, and the grant's `binding`
unchanged. When the record declares a `resource_realm`, the binding also carries
`resource_space`: the hex SHA-256 of the UTF-8 text
`loom-source-worker-realm-v1`, `org`, `profile_digest` and the realm, each
followed by a NUL byte except the realm. Equal realms thus match only within one
organization and profile. The digest keeps the realm itself off the wire, but
anyone who can read Loom's account rows can confirm a realm they guess. The
statement carries no credential, realm, bearer audience, endpoint or document
data. Enrollment holds one of four slots of its own, separate from read slots,
until it replies or the request disconnects.

## A person's own authorization

A profile may carry an `authorization` block: every address and value an
authorization-code grant for an account of that profile uses, written where an
operator reviews it. The worker checks the block when it starts, reads the two
credential files it needs and serves three routes through which Loom runs the
grant for a person and ends it: one answers the address the person's browser
opens, one redeems the code the browser brings back and writes the connection
into the worker's own prefix of the secret mount, and one deletes that
connection's token when the person disconnects. Loom relays all three with
signed grants and never holds the token, the code verifier or the client
secret.

This profile holds every field of the block, as an operator writes it so that
a person authorizes their own account through it:

```json
{
  "organizations": ["tenant"],
  "config": {
    "endpoint": "https://mcp.example/rpc",
    "bearer_audience": "https://mcp.example/rpc",
    "limits": { "max_wire_bytes": 2000000 }
  },
  "authorization": {
    "authorization_endpoint": "https://login.example/oauth2/authorize",
    "token_endpoint": "https://login.example/oauth2/token",
    "client_id": "loom-source-worker",
    "redirect_uri": "https://loom.example/source-accounts/callback",
    "scopes": ["documents.read", "offline_access"],
    "client_secret_file": "client-docs",
    "resource_realm": "workspace-7"
  }
}
```

- `authorization_endpoint` and `token_endpoint`: `https` URLs under the spelling
  rule of the profile's `endpoint`, at most 2,048 characters. The worker calls
  only the token endpoint; the person's browser opens the other.
- `client_id`: 1 to 255 visible ASCII characters.
- `redirect_uri`: an `https` URL under the same rule, or for a local install an
  `http` URL under it whose host is written exactly `localhost`, `127.0.0.1` or
  `[::1]`.
- `scopes` (optional): at most 32 distinct values, each 1 to 255 visible ASCII
  characters other than `"` and `\`, and at most 2,048 characters when joined by
  one space, which is what a token record's `scope` holds. An empty or absent
  list sends no scope.
- `client_secret_file` (optional): the name of a file in
  `/run/loom-source-worker/credentials`, matching
  `^client-[a-z0-9][a-z0-9-]{0,54}$` and never a path. Leave it out for a public
  client. Two profiles may name one file.
- `resource_realm` (optional): the [realm](#resource-profile-and-credential-example)
  of every account authorized through the profile, 1 to 255 visible ASCII
  characters. Set it only when one resource ID names one upstream object for
  every such account.

A profile with a block needs `config.bearer_audience`, which is the audience of
every account authorized through it, and the configuration needs
`"enrollment": true`: Loom links such a connection through the enrollment route.
A block with an unknown key, a field outside these rules, no audience or no
enrollment stops the worker with `invalid worker configuration`; a state key or
client secret that is missing, of another size or not a secret file stops it
with `invalid state key file` or `invalid client secret file`. A profile's
digest covers its block with every default. A profile without a block has the
digest it has under a worker version that knows no block, so its records and
approvals stay as they are.

**The grants.** Both routes take one grant of the enrollment family: the same
issuer key and audience as an [enrollment](#enrollment) grant, a life of at most
30 seconds and the same `binding`, whose `generation` is `1` because the
connection is new. Everything a route needs is inside the grant:

- `authorize_start`: `iss`, `aud`, `iat`, `exp`, `operation`, `binding` and
  `state`, 1 to 512 visible ASCII characters that Loom chooses.
- `authorize_finish`: `iss`, `aud`, `iat`, `exp`, `operation`, `binding`,
  `code` (1 to 2,048 characters from space to `~`) and `key_id` (16 lowercase
  hexadecimal characters).

A grant with any other claim, operation or shape is `denied`, and so is a read
grant or an enrollment grant on these routes and one of these grants on any
other route.

**The start.** `POST /v1/authorize/start` answers
`{"authorization_url": "<address>", "key_id": "<id>"}`. The address is the
block's `authorization_endpoint` with these percent-encoded parameters:
`response_type=code`, `client_id`, `redirect_uri`, `scope` (the block's scopes
joined by one space, left out when there are none), `state` (the grant's,
unchanged), `code_challenge`, `code_challenge_method=S256` and `resource` (the
profile's `bearer_audience`). The challenge is the SHA-256 of a code verifier
that the worker derives from the grant's nonce under the state key, so the
worker stores nothing between the two calls and any replica with the same key
finishes what another started. `key_id` is the first 16 hexadecimal characters
of the state key's SHA-256; Loom sends it back with the finish. The start reads
no record and calls no endpoint. An address over 8,192 characters answers
`unavailable`.

**The finish.** `POST /v1/authorize/finish` answers
`{"status": "ok", "generation": 1}` once the connection holds its token:

1. A `key_id` that is not this replica's answers `denied` before any call: a
   verifier from another key would spend the code for nothing.
2. The worker creates the binding record, which succeeds only where the path
   holds nothing. Only the call that created it redeems the code. Any other call
   answers for the record it finds: `ok` when that record is this binding's and
   its token is stored, `unavailable` when the token is not stored, `denied`
   when the record is revoked, an operator's or another binding's, and
   `unavailable` when the record cannot be read: a removed one, or an operator's
   that has expired.
3. It sends one `POST` to the block's `token_endpoint` with the form fields
   `grant_type=authorization_code`, `code`, `redirect_uri`, `code_verifier` and
   `resource`. A client with a `client_secret_file` authenticates with HTTP
   Basic over the form-encoded client id and secret; a public client sends
   `client_id` in the form. The request goes to the endpoint's one public
   address under the rule of the profile's `endpoint`, on a connection the
   worker opens for it and does not keep, follows no redirect and ends when the
   grant expires.
4. It stores the reply only when the status is `200`, the body is an
   uncompressed JSON object of at most 32,768 bytes, `token_type` is `bearer` in
   any letter case, `access_token` is visible ASCII of at most 8,192 characters,
   `expires_in` is a positive integer, `refresh_token` if present follows the
   access token's rule and every space-separated value of `scope` if present is
   one of the block's scopes.

A token endpoint that answers `400`, `401` or `403`, and a `200` whose reply
fails that check, has spent or refused the code: the worker revokes the binding
record and answers `denied`, without reading an error body. A redirect, any
other status, a connection failure and a secret mount that fails answer
`unavailable`; a slow endpoint or mount answers `timeout`. In those two cases
the binding record stays active with no token record, a token the mount did not
store is lost, and the person starts again under a new connection. A binding
record without a token record holds no credential and reads as `reconnect`; the
operator may delete it.

After its token write the finish reads the binding record again. When that
record is no longer active, a revocation landed between the two writes: the
finish deletes the token it wrote and answers `denied`.

**The revocation.** `POST /v1/authorize/revoke` ends a connection when its
person disconnects it in Loom, which has stopped reading through the account
before it asks. The grant's operation is `authorize_revoke` and its claims are
exactly `iss`, `aud`, `iat`, `exp`, `operation` and `binding`: no `state`, `code`
or `key_id`. The binding names the organization, the requester, the worker, the
profile digest, a fresh nonce, the connection and the generation Loom stores
for the account, which is 1 or more. The route answers
`{"status": "ok", "credential": "deleted"}` or
`{"status": "ok", "credential": "kept"}`:

1. For a record with `"auth": "oauth"` whose binding names the grant's worker,
   organization, owner, connection and profile digest, the worker writes
   `"state": "revoked"` into the binding record and then deletes every version
   of the token record, and answers `deleted`. The binding is marked first: a
   read loads it before the token and refuses a revoked one, and a refresh in
   flight writes over a version the delete removed, so its write is refused.
2. A record an operator wrote (`anonymous` or `bearer`) and a record of another
   binding are left as they are, and the answer is `kept`.
3. For a connection with no record, a worker whose profile carries a block and
   admits the grant's organization creates the binding record a finish would
   create and revokes it, then deletes the token path and answers `deleted`. A
   finish still on its way finds a revoked record and redeems nothing. The
   record left behind holds no credential.

A second call answers the same word and writes nothing. The revocation needs no
state key and no client secret, and calls no endpoint: the reviewed profile
names no revocation endpoint, so the token is deleted here and not revoked at
the authorization server. A mount that fails answers `unavailable` and a slow
one `timeout`; Loom then reports the deletion as pending, and the person's next
disconnect asks again.

**The state key.** Mount the same value in every replica. It protects an
authorization while it is in flight, which is at most ten minutes, so replacing
it ends the authorizations in flight and no stored connection.

**The records.** A connection the worker writes is two records in its prefix:

- `<worker id>/<connection id>`: the binding record, written once and never
  overwritten: the fields of an operator's record with `"auth": "oauth"`, the
  profile's audience, the block's realm if it names one, and no `token` or
  `expires_at`. An `oauth` record with either field, or without its audience,
  answers `denied`. The worker revokes such a connection by writing
  `"state": "revoked"` into it and removes no binding record.
- `<worker id>/<connection id>/token`: the token record, `access_token`,
  `expires_at` (Unix seconds), an optional `refresh_token` and `scope`. Each
  write names the version it replaces, so of two writers over one version one is
  refused. A deleted or destroyed version is replaced the same way, by its
  number, never by deleting the path first.

A read and an enrollment of an `oauth` record load its token record after the
binding record, and use the stored access token with the record's audience. The
profile must carry an authorization block and have that audience, else the
answer is `denied`; a token record that is missing, deleted or destroyed
answers `reconnect`, and so does one past its `expires_at` that holds no
`refresh_token`. The recheck before each upstream request reads the binding
record alone.

**The refresh.** A read, an access check and an enrollment refresh a token
record they load when it holds a `refresh_token` and has 60 seconds or less to
its `expires_at`, or is past it. The worker sends one `POST` to the block's
`token_endpoint` with the form fields `grant_type=refresh_token`,
`refresh_token` and `resource`, no `scope`, and the client authentication,
address rule and reply check of the finish, within 10 seconds. A grant that
names another organization or profile than the binding record is `denied`
before the token record is loaded, a read and an enrollment alike, so no other
profile's endpoint is sent the refresh token. A refresh rewrites the token
record alone, over the version the load read, and never the binding record, so
the connection's generation, the Loom account and its sources stay as they are.
There are three outcomes:

- A reply that passes the check is stored, and the read goes on with the new
  token: the reply's `access_token` and expiry, and its `refresh_token` and
  `scope` where it names them, else the stored ones.
- A `400` whose JSON body has `error` equal to `invalid_grant` ends the grant.
  The worker rewrites the token record expired and without its refresh token,
  so this load and every later one answer `reconnect` without calling the
  endpoint, and the person authorizes again.
- Any other reply, a redirect, a connection failure and a slow endpoint write
  nothing: a token that has not expired is used, and an expired one answers
  `unavailable`.

A write the mount refuses because another replica wrote first is dropped: the
load uses the record that is stored, and answers `reconnect` when that record
has expired or is gone. A process runs one refresh a connection at a time, and
loads that arrive meanwhile wait for it. The refresh runs apart from the read
that started it, so a token the endpoint rotated is stored even when that read
has timed out. Two replicas that refresh one token in the same instant present
the same refresh token: against an authorization server that revokes a refresh
token presented twice, that can cost the person one reconnect. A record without
a refresh token is used until its `expires_at` and answers `reconnect` after
it.

**Erasure.** Loom sends the same revocation for each account of a person it
deletes and of a collection it erases, and for a connection whose finish it could
not link, and completes an erasure only after the worker confirmed each one. It
can ask only the workers and profiles its routes file names. Before removing a
worker or a profile from the routes file, delete that worker's or profile's
token records (`<mount>/metadata/<worker id>/<connection id>/token`) in the
mount: Loom skips their accounts and logs `worker_credential_unreached` with the
worker's id. Token records that no account in Loom names, after a restore of
Loom's Postgres, a rollback or a `worker_account.orphaned` audit row, are deleted
the same way.

**The mount policy.** Give the token of a worker with a block `create`, `update`
and `read` on `<mount>/data/<worker id>/*`, and `delete` on
`<mount>/metadata/<worker id>/+/token`, which removes every version of a token
record. It can then delete no binding record and no record an operator wrote. A
worker with no block keeps `read` alone.

**Upgrade order.** Upgrade every worker replica before adding a block to any
profile: a worker build that knows no block refuses to start on a configuration
that holds one, and answers `unavailable` for every read and enrollment of an
`oauth` record. Before rolling back to such a build, remove the blocks. Add
`person_authorization` to Loom's routes file only once every Loom server and
every worker replica serve the revocation. Before rolling a Loom server back to
a build that does not send it, remove the key and delete the token records under
the worker's prefix: that build erases its account rows without asking the
worker. People connect again after it.

## Responses

The read handler returns JSON: `200` with `ok` on success, `403` for `denied`,
`409` for `reconnect`, `422` for `unsupported`, `429` for `overloaded`, `503`
for `unavailable`, and `504` for `timeout`. DNS resolver outages, connection
errors, upstream 408, 429 and 5xx and an expired stateful MCP session return
`unavailable`. A credential backend 401 or 403, which refuses the worker's own
token or policy, and any other backend error return `unavailable`; a missing
record, a deleted or destroyed version, an expired bearer token and a bearer
record without its token or audience return `reconnect`, and a revoked or
mismatched record `denied`. DNS timeouts and a credential lookup past
`vault.timeout_seconds` return `timeout`. Prohibited addresses return `denied`,
as does an endpoint name that does not resolve or resolves to no address. Any
retry needs current authority and a new session; the worker does not retry
inside the failed read. The handler refuses a body or query with `400` and
`invalid`.

A refusal body is `{"status": "<code>"}`. One read refusal adds a reason: when the
upstream answers the resource request itself with HTTP 403 (the `resources/read`, or the
mapped read's `tools/call`, inside an opened session), the worker answers `403` with
`{"status": "denied", "reason": "upstream_access"}`, the upstream's word that the
account cannot read the resource. Of the worker's answers, only that body retires a
stored copy at once. An upstream 403 to `initialize`, to tool discovery (`tools/list`),
to the GET stream or to the closing `DELETE` may come from a network policy in front of
the upstream, so it stays a plain `denied`, as does every refusal the worker makes
itself (a grant that fails to verify, an issuer, lifetime or operation it refuses, a
missing bearer, a record or binding that no longer matches, a document naming another
resource, an upstream redirect). A worker build without the reason never sends it, so
Loom never retires a copy on its denial; its source's copies stop being served once that
copy's access goes unconfirmed past Loom's stale window. A copy answering `unsupported`
follows Loom's lapsing rule with either build.

The [listing](#listing-and-search) handler answers the read handler's statuses
with the same codes. It never sends the reason: an upstream 403 to its
`resources/list` or to the mapped search's `tools/call` is a plain `denied`,
because a listing names no resource. A profile that lacks the operation, a reply
of another shape and a page past a limit answer `unsupported`.

The [watch](#watching) handler answers the read handler's statuses with the
same codes and never the reason: `429 overloaded` when no read slot is free, no
session is left under `watch_sessions` or the session holds 8 other sources,
`unsupported` for a server reply of another shape or a limit, and `400 invalid`
for a query string, a body that fails its checks, another content type, a
content or transfer encoding, or a body not sent within 5 seconds.

The enrollment handler answers the same statuses for a refused grant
or record, `429 overloaded` when its slots are full, and `400 invalid` for a
query string, a body other than `{}`, another content type, a content or
transfer encoding, or a body not sent within 5 seconds. With `enrollment` off,
the route answers `404`.

The three authorization handlers answer `200` with the bodies in
[a person's own authorization](#a-persons-own-authorization), `403 denied`,
`503 unavailable` and `504 timeout` as that section says, `429 overloaded` when
the four enrollment slots, which they share, are full, and `400 invalid` for a
query string, a body or a transfer encoding. A refusal body is
`{"status": "<code>"}` with no other text. A worker with no authorization block
answers `404` on all three.

The handler's `429 overloaded` means no read slot is available. The listener
enforces a separate connection and task limit before the handler runs. When that
limit is reached, the listener returns a plain-text `503` that the TLS proxy
passes through. Callers must handle that `503` without expecting the worker's
JSON envelope. The TLS proxy also answers with nginx's HTML error page, without
that envelope: `404` for any request other than an HTTP/1.1 `POST` to one of the
nine routes, query strings included, `413` for a body over one byte on a read,
listing, capabilities or authorization route, over two on the enrollment route or
over 524,288 on the watch route,
`400` for a one-byte body on a read, listing, capabilities or authorization route,
an enrollment request whose declared length is not two bytes, a watch request
that declares no length or a length of 0, chunked transfer encoding, a duplicate `Authorization` header, an oversized header or a missing,
untrusted or expired client certificate (some TLS stacks see a handshake alert
for the last two instead), `414` for a request line over the header buffer, and
`502` while the worker is stopped or restarting.

## Docker Compose

`compose.yaml` starts the worker and its TLS proxy only when the `source-worker`
profile is selected. It needs Docker Engine 28 or later, which provides the
isolated gateway mode of the `worker-ingress` network. Place the worker
configuration and public grant verifier, and with `vault.custom_ca` the
`vault-ca.pem` roots, under `operator/worker/config`, the credential service
token and any enrollment key under `operator/worker/credentials`, and the TLS
server chain, private key and trusted client CA under `operator/proxy`. Supply
these files through deployment secret management and keep them out of the image
and repository. The proxy reads `server-chain.pem`, `server-key.pem` and
`client-ca.pem` from `operator/proxy`; nginx runs as UID and GID `10001`, so
make `server-key.pem` readable only by root and GID `10001`, for example owned
by `root:10001` with mode `0440`.

The proxy is reachable only from the internal `worker-ingress` network. Attach
the approved grant issuer to that network and configure it to verify the proxy
certificate by name and present its own client certificate. The manifest does
not publish a host port. Only the worker joins the egress network. Restrict that
network to approved MCP hosts, DNS and the credential backend through host or
infrastructure policy; Compose network membership alone does not allowlist
outbound destinations.

The hosted package test uses owned SDK resource and mapped-tool servers with
synthetic accounts. The separate deployment smoke uses the Compose image and
proxy with synthetic certificates and a credential fixture. These tests do not
qualify production credential infrastructure or a particular external service.

## Running the sync worker

`loom-source-sync` is the package's second entry point. It syncs the document
sources an administrator assigned to one service account
(`knowledge.source.worker_assign`) into shared namespaces: it claims a source,
reads it with the reader its profile names, uploads what changed and commits,
one turn at a time. It opens no listener, holds no sealed credential, writes no
file and keeps no state: a turn that stops anywhere is resumed by the next
claim from the checkpoint Loom holds. The
[guide](../docs/guides/document-worker-as-a-service.md) has the deployment from
profile to status.

A turn paces its reader's steps (a page of the listing, a fetch, a removal or
move check) to a share of its source's upstream budget, and a step that sends
more than one request sends the rest at the reader's own pace: Loom answers the
share on the claim, each later exchange renews it
(`knowledge.source.worker.renew` when no other is due), and a rate-limit answer
from the upstream ends the turn and rides its last commit, so every caller of
the budget waits as the upstream asked
([upstream budgets](../docs/architecture/upstream-budgets.md#remote-holders)).

The process reads one settings file, named by the environment variable
`LOOM_SOURCE_SYNC_CONFIG`. It is a JSON object; an unknown or repeated key
stops the process.

| Key                  | Value                                                                                      |
| -------------------- | ------------------------------------------------------------------------------------------ |
| `loom_origin`        | Where Loom is served, written exactly as `https://host[:port]`. Another scheme is refused. |
| `loom_ca_file`       | Optional. PEM roots that verify Loom, for a deployment with its own CA.                    |
| `loom_token_file`    | The file that holds the service account's token.                                           |
| `org`                | The org whose sources the worker claims.                                                   |
| `profiles_dir`       | The directory of the approved profiles, one a `*.json` file.                               |
| `poll_seconds`       | The longest wait between two claims, 15 to 3600 seconds. Default 60.                       |
| `documents_per_turn` | The uploads one turn sends at most, 1 to 1000. Default 40.                                 |

Every path is absolute. The token file is a regular file owned by root or the
worker's user with mode `0400` or `0440`. The worker reads it before each
request, so a rotated file is used by the next request, and sends the token only
in the `Authorization` header of a request to `loom_origin`: it follows no
redirect and reads no proxy setting from its environment. A token file that
cannot be read when the process starts stops it.

**The token's role.** The token is a service account's own token, not one that
acts for a person. Loom answers its claim with the sources assigned to its
subject, in the namespaces where the token holds the writer role, and with
nothing else. Give it the writer role on the namespaces it syncs and no role
elsewhere.

**Profiles.** A profile is a JSON object `{"reader": "<name>", ...}`: the reader
to run and that reader's own configuration. Its digest is the SHA-256 of its
canonical JSON (sorted keys, no spaces, UTF-8), so every spelling of one profile
has one digest. `loom-source-sync --check` parses the settings and the profiles,
prints each profile's digest beside its file name, and exits without sending a
request; an administrator passes that digest as `--profile-digest` when
assigning a source. A profile with a field profile (`fields`) adds how many
paths it keeps and redacts: `<digest>  wiki.json  fields keep=3 redact=1`. The
worker claims only a source whose digest it holds. What a reader reaches comes
from its profile alone: a claim names no address, root or credential. Two keys
are the same for every reader:

- `origin`: the upstream's `https://host[:port]`, or `http://address[:port]` where
  the address is a loopback literal.
- `credential_file`: an absolute path to a file that holds a bearer credential,
  under the rules of the token file. It needs an `https` `origin`. The worker reads
  it before each request and sends it only to `origin`, following no redirect.

A `profiles_dir` that cannot be listed, a file that is not a profile, more than
64 profiles or 16 reader names, and a profile its reader does not admit stop the
process when it starts. A profile whose reader this build has no class for is
held: its source's turn ends `blocked` with the reason `tool_not_allowed`. The
profiles are read when the process starts; restart it after changing one.

A profile may claim capability words in a `conformance` block, judged on fixtures
recorded from its upstream. `loom-source-sync qualify --offline --profile FILE`
runs the conformance harness on the fixtures, `--live` then against the upstream,
reading the profile as the source `--namespace` and `--item` name, and
`--fixtures-digest DIR` prints the digest the block pins its fixtures by; it exits
0 when every claimed word is proven, 1 when one failed and 2 for a profile it
cannot qualify. `--offline --mapping FILE` qualifies a read mapping's block the
same way, and exits 0 with the digest of a mapping that loads and holds no block.
A turn runs the same harness when the server asks it to
([qualify a profile](../docs/guides/document-worker-as-a-service.md#qualify-a-profile)).

`loom-source-sync spec-check [MAPPING] [--profile FILE]` checks a read mapping, a
profile or both offline, before anything is recorded: the format, the complexity
budget and no credential written in either. It reads no settings file, opens no
connection and never opens the credential file a profile names. Each finding is a
line, `<file>: <JSON path>: <reason> (<code>)`, and never shows a value; with
none, each file's digest is printed. A field profile (`fields`) in a mapping or a
table profile is checked as the worker loads it. A refused entry is named
`keep[<n>]` or `redact[<n>]`, and a key written twice in it or a key beside
`keep` and `redact` by the object that holds it, such as `$.fields.redact`, never
by its path; the credential rules do not read it, since its paths are the
upstream record's. It exits 0 when nothing
is found, 1 with a finding and 2 for a usage error or a file it cannot read.
`qualify` runs the same checks first and exits 2 on a finding
([draft and check a spec](../docs/guides/document-worker-as-a-service.md#draft-and-check-a-spec)).

**The loop.** After a turn that ended, the next claim follows at once. When
nothing is due, or a rate limit of Loom ended the turn, the worker waits what
that answer asked, `poll_seconds` at most and up to a tenth longer, so workers
started together spread out. A server that does not serve the turn ops is asked
again every `poll_seconds` and logged about once a day. A claim that fails is
sent again after `poll_seconds` at most and logged as
`source claim failed: code=<CODE>`, once a day for each code. With no profile
the worker sends no claim. A document whose upload is over the request cap of
Loom, or of a proxy in front of it, is counted `too_large` and the turn goes on.

**Stopping.** `SIGTERM` stops the process. A request to Loom in flight is
awaited to its answer and none is sent after it; a wait a rate limit asked for
ends at once. A turn that is reading its upstream goes on until its next
request to Loom, within the turn's lease. The turn's lease ends by its age and
the next claim resumes from the committed checkpoint.

The worker logs one line a turn, with the source's namespace and name, the
outcome and the counts, and never a claim, a title or a document's text. It
exposes no health endpoint: a source's status is read in Loom.

One process runs one turn at a time. For more throughput run more processes
under more service accounts.

In `compose.yaml` the `source-sync` profile starts the sync worker alone. Place
`config.json`, and the CA roots when `loom_ca_file` names them, under
`operator/sync/settings`, the profiles under `operator/sync/profiles`, and the
token and any credential file under `operator/sync/credentials`. The
[chart](chart/README.md#the-sync-deployment) runs it as a second Deployment.
