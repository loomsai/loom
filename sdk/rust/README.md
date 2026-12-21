# clickhouse-loom

Use [ClickHouse Loom](https://loom.clickhouse.com/docs/) from Rust. Loom is a
self-hosted server for shared long-term AI agent memory, document search and
code indexing.

> **This is not an officially supported ClickHouse product.** [Details](https://github.com/ClickHouse/loom/blob/main/README.md#support)

This crate connects to a separately deployed Loom server backed by ClickHouse.
The server image is `ghcr.io/clickhouse/loom`. Use a local single-user installation
or connect to a team deployment managed by your operator.

`Client` provides typed calls for every operation in the server registry.
Calls are async and use the application's Tokio runtime. The optional `blocking`
feature provides the same operations through a synchronous client.

## Install

From your application's directory, install from crates.io:

```bash
cargo add clickhouse-loom
```

Cargo records the selected version in your application's `Cargo.toml` and
resolves its dependencies automatically.

To install from source, clone this repository and add the SDK by path:

```bash
cargo add clickhouse-loom --path ../loom/sdk/rust
```

The equivalent `Cargo.toml` dependency is:

```toml
[dependencies]
clickhouse-loom = { path = "../loom/sdk/rust" }
```

Adjust the path to your checkout.

Use the current stable Rust and Cargo toolchain for installation from crates.io.
The SDK source supports Rust 1.85+, but resolved dependencies may require a newer
toolchain.

`cargo install` installs executables. This SDK is a library added to your
application's dependencies. The crate name is `clickhouse-loom`; Rust imports it
as `clickhouse_loom`.

The crate uses reqwest with Rustls and HTTP/2. It also depends on
serde, serde_json, Tokio, rand, uuid, httpdate, log, derive_more, base64,
unicode-general-category, tempfile, filetime, hostname and, on Unix, libc.

## Upgrade from `0.1.2`

The `0.2` crate includes changes to generated Rust APIs. Move required
constructor arguments that became optional to the corresponding builder
methods:

| `0.1.2`                                                      | `0.2`                                                                  |
| ------------------------------------------------------------ | ---------------------------------------------------------------------- |
| `ConversationGetInput::new(thread_id)`                       | `ConversationGetInput::new().thread_id(thread_id)`                     |
| `ConversationSearchInput::new(query)`                        | `ConversationSearchInput::new().query(query)`                          |
| `ConversationDeleteInput::new(thread_id, confirm_thread_id)` | `ConversationDeleteInput::new(confirm_thread_id).thread_id(thread_id)` |
| `KnowledgeIngestInput::new(upload_id, source_uri)`           | `KnowledgeIngestInput::new(source_uri).upload_id(upload_id)`           |

Read `ConversationHit::said` instead of `role`, and
`ConversationDeleteOutput::deleted_at` instead of `tombstoned_at`. Remove uses
of `MemorySetFromMessagesInput::recalled_keys` and `RunGetOutput::memories_written`,
which are no longer exposed. Match `MemoryImportResultReason` and
`TuneProposalTarget` by variant name rather than casting to an integer.

## Use

The example uses `#[tokio::main]`. If your application does not already enable
Tokio's `macros` and `rt-multi-thread` features, add this dependency to its
`Cargo.toml`:

```toml
[dependencies]
tokio = { version = "1", features = ["macros", "rt-multi-thread"] }
```

For a local [single-user installation](https://github.com/ClickHouse/loom/blob/main/docs/getting-started/quickstart.md),
connect to `http://localhost:7777` with org `dev`, namespace `local` and no token:

```rust
use clickhouse_loom::{Client, SearchRequest, SetRequest};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let bot = Client::builder("dev", "local", "my-agent")
        .base_url("http://localhost:7777")
        .build()?;
    let mut write = SetRequest::new("deploy_window", "Deploy Tue/Thu, never Friday");
    write.memory_type = Some("semantic".into());
    write.tags = Some(vec!["deployment".into()]);
    bot.set(write).await?;
    let memory = bot.get("deploy_window").await?;
    let mut search = SearchRequest::new("when do we deploy");
    search.top_k = Some(5);
    let hits = bot.search(search).await?;
    if memory.found {
        println!("{}", memory.value);
    } else {
        println!("not found");
    }
    println!("{:?}", hits.results.iter().map(|hit| &hit.memory_key).collect::<Vec<_>>());
    bot.delete("deploy_window").await?;
    Ok(())
}
```

The crates.io package includes the generated operation methods, request builders
and examples. The [Rust SDK reference](https://loom.clickhouse.com/docs/reference/rust-sdk/)
covers installation, identity, calls and errors. Run the examples from a checkout
as described in the [examples guide](examples/README.md).

For a team deployment, use your account's org and namespace with a writer token.
Set the server address through `.base_url(...)` or `LOOM_BASE_URL`, and the token
through `.api_key(...)` or `LOOM_API_KEY`. Obtain a token from **Settings → Tokens**
or ask your operator to mint one. CI and service processes can supply the address
and token through the environment.

Server setup is covered in the
[deployment guide](https://github.com/ClickHouse/loom/blob/main/docs/operations/deployment.md).

## Configuration

`Client::builder(org, namespace, agent)` accepts `base_url`, `api_key`, `timeout`,
`user_id`, `session_id`, `run_id`, `retry`, `pacing`, `ratelimit_max_wait`,
`profile`, `credential_provider`, `consumer`, `session_protection` and
`declare_session_protection`.
The default timeout is 60 seconds per attempt. It covers the whole HTTP request
and response body. An explicit `.base_url(...)` selects the server. Otherwise,
the SDK uses the profile or provider's server when it has one, then
`LOOM_BASE_URL`, then `http://localhost:7777`. An explicit server must match a
profile or provider's server binding.

### Authentication

A nonempty `.api_key(...)` uses that token. Alternatively, select
`.profile(...)` or `.credential_provider(...)`; configure only one of these
credential sources. An explicit profile or provider takes precedence over
`LOOM_API_KEY`.

Without an explicit credential source, the SDK checks:

1. A nonempty `LOOM_API_KEY`.
2. The profile selected by `LOOM_PROFILE` (default `default`) in
   `.loom/credentials` in the user's home directory, if its server matches the
   selected server.
3. The first line of `.loom/token` in the user's home directory.

`.api_key("")` and empty environment values are treated as unset; they do not
disable credential discovery. Requests carry no Authorization header only when
no credential is found, or an explicit provider returns an empty token. For an
unauthenticated local connection, check that no matching stored login or legacy
token is present.

Sign in with the Loom CLI, then select that profile:

```bash
loom login --profile team
```

```rust
use clickhouse_loom::Client;

let bot = Client::builder("my-org", "my-namespace", "rust-agent")
    .profile("team")
    .build()?;
let memory = bot.get("preference").await?;
```

The profile supplies its server and tokens. `StoredLogin::from_file(path, profile)`
reads a profile from an application-selected credentials file; pass it to
`.credential_provider(...)`. Applications can also implement
`CredentialProvider` to supply and replace tokens themselves.

Stored login refreshes an access token when it has at most 60 seconds left.
Concurrent refreshes share a credentials-file lock and save rotated tokens before
returning them. If renewal is temporarily unavailable, an unexpired token that
has not been rejected can still be used. Otherwise, the call returns a
retryable `Error::Credentials`. A revoked refresh token requires `loom login`
again. A credential error that tells you to sign in names the whole command in
its text, such as `loom login --server https://loom.example.com --profile team`:
the login's server and profile. A profile that cannot be read when the client is
built names the address given to `.base_url(...)`, else the profile alone, and
`<server-url>` stands for an address the client does not accept or that holds
an `@`. Match on the error variant, not on the text.

On HTTP 401, the SDK asks the provider to replace the rejected token and resends
only if it changed. An unchanged token or a second rejection ends authentication
retries. After an attempt that may have run, a token for another principal, or one
whose principal the SDK cannot read, ends the call with that attempt's error, since
the server replays a key only to its principal; an operation the server keeps no
answer of (a read, or one of kind `idempotent, no replay`) is resent. Fixed API keys
are not refreshed. These rules apply to the async and blocking clients and
to routes outside the op registry.

### Identity and request defaults

Builder identity values apply to declared caller and authorship fields.
`knowledge_add` and `knowledge_upsert` receive agent and session identity;
`observe_record` receives user, session and run identity. `conversation_create`
and `conversation_append` receive the bound run identity. Procedure run recording
keeps explicit procedure author and session selectors. Recall filters keep
their explicit values. A bound run labels reads through `X-Loom-Run-Id`;
`run_get` and `run_complete` keep the request's target run ID.
Search defaults to `agent="*"` and omits user, session and namespace-scope filters.
The server chooses its default namespace scope.
Use `.agent_id(...)`, `.namespace_scope(...)`, `.user_id(...)` or `.session_id(...)` to
filter a search explicitly. Org and the addressed namespace remain bound to the client.

Set requests support JSON values, memory type, tags, TTL, confidence and
`if_match_sha256`. Accepted JSON values are objects, arrays, strings, numbers
and booleans. Top-level `null` is not accepted. Options are sent only when `Some`;
zero, false and empty collections remain values. Unset options use server defaults.
Search requests support top-k, tags, memory type and search mode.

`set`, `get`, `search` and `delete` take those inputs only. The past-time inputs
(`known_as_of`, `as_of`, `as_of_basis`, `stated_dates_only`, `version`) and the
review inputs (`reviewed_only`, `include_proposed`, `proposed`, `citations`) are
on the generated requests `MemorySearchInput`, `MemoryGetInput` and
`MemorySetInput`, sent with `memory_search(...)`, `memory_get(...)`,
`memory_set(...)` or `send`. `Client::call` sends any field by name
(see [Generic calls](#generic-calls)).

```rust
use clickhouse_loom::{CallOptions, MemorySearchInput};

let result = MemorySearchInput::new("deploy window")
    .known_as_of("2030-01-01T09:00:00Z")
    .reviewed_only(true)
    .send(&bot, CallOptions::default())
    .await?;
println!("{} hits, degraded: {:?}",
    result.data.results.len(), result.metadata.degraded);
```

### Session protection

A deployment with mirrored sources answers a session-content operation only to a
client that declares session protection. The declaration is a promise: text of a
private source reaches nothing the application sends later on its own.

- `.session_protection(store)` gives the client a `SessionProtectionStore`, the
  durable state of one conversation. The application owns it and gives the same
  store to every client of that conversation. A store alone sends no declaration.
- `.declare_session_protection(true)` sends `X-Loom-Session-Protection: v1` on
  every request. Without a store, `build` fails with `Error::Configuration`.

A store has two methods and two states. `read` returns `Clean` or `Protected`, and
an error for a missing, damaged or unreadable state. `mark` returns only after the
protected state is durably stored; the client calls it for every flagged answer and
for every answer it cannot check. The state only moves from clean to protected. The
client calls both methods on Tokio's blocking thread pool, so a store may read a
file or a database. The client's timeouts bound the HTTP exchange and not the
store: a store call that does not return holds the client's call that waits for it.

```rust
use clickhouse_loom::{
    Client, Error, SessionProtectionState, SessionProtectionStore, SetRequest,
};
use std::{fs, io::Write, path::PathBuf};

type StoreError = Box<dyn std::error::Error + Send + Sync>;

/// A file the application created, holding `clean`, when the conversation began.
struct StateFile(PathBuf);

impl SessionProtectionStore for StateFile {
    fn read(&self) -> Result<SessionProtectionState, StoreError> {
        match fs::read_to_string(&self.0)?.as_str() {
            "clean" => Ok(SessionProtectionState::Clean),
            "protected" => Ok(SessionProtectionState::Protected),
            _ => Err("unknown session protection state".into()),
        }
    }

    fn mark(&self) -> Result<(), StoreError> {
        // Opened without truncation: a concurrent `read` never sees an empty file.
        let mut file = fs::OpenOptions::new().write(true).open(&self.0)?;
        file.write_all(b"protected")?;
        Ok(file.sync_all()?)
    }
}

async fn example(state: PathBuf) -> Result<(), Error> {
    let client = Client::builder("my-org", "my-namespace", "my-agent")
        .session_protection(StateFile(state))
        .declare_session_protection(true)
        .build()?;
    client.set(SetRequest::new("deploy_window", "Deploy Tue/Thu")).await?;
    Ok(())
}
```

With a store, the client:

- marks the store before it returns an answer the server flagged with
  `mirrored: true`, and before it yields the `AssistantEvent::Mirrored` of an
  assistant stream;
- withholds an answer or a stream event it cannot check, marks the store and does
  not retry: a body that is not one JSON object, a body that is not UTF-8 or
  starts with a byte order mark, one whose arrays and objects nest more than 127
  deep, a body that did not arrive whole and a flagged answer whose mark the store
  did not confirm. On the assistant's route these are also an answer that is not
  an event stream, a stream whose body fails while it is read (a read timeout, a
  transport failure, the body limit, a byte that is not UTF-8), a body that ends
  inside an event and an event with empty data;
- marks the store for an answer that ends before it was checked to its end: a
  call or a stream the caller drops once the answer began, a stream past its
  total deadline, and a stream the client stops reading at an event it checked
  (the text limit, an event of a known kind it cannot read). The caller does not
  wait for this mark: the client holds back its own automatic sends at once and
  hands `mark` to the blocking pool or, where no Tokio runtime is entered on the
  thread that drops it, calls `mark` on that thread before the drop returns;
- marks nothing for a stream that ends between events: at `[DONE]`, at the
  server's error event, or where the body ends before `[DONE]`, which returns
  `AssistantStreamError::Incomplete`;
- checks every operation answer, every refusal and every body `request_json`
  decodes; on `request`, it checks a body whose media type names JSON and refuses
  an event stream read whole (read the assistant's stream through `assistant()`).
  A document `knowledge_download` served with status 200 is the stored file's
  bytes and is returned as they are.

With or without a store, the client decodes an answer whose arrays and objects
nest up to 127 deep, the bound of its JSON decoder, where the other Loom clients
read 512 deep. The depth is bounded while the answer is parsed, so every value
of a key written twice counts. With a store a deeper answer is withheld; without
one, decoding it into a type that keeps the nested value fails with
`Error::Protocol`. An escape for half of a surrogate pair is read as U+FFFD, and
a number of any length keeps its digits as written.

`client.with_automatic_capture()` returns a client for what the application sends
on its own: a hook, a callback, a background flush. Its calls of a session-content
operation, of an operation this crate does not know and of every route request are
refused once the store reads protected or cannot be read, and always on a client
without a store. Calls an agent chose go through the client it was made from,
which the store's state never refuses. Clones share the store: `with_retry`,
`with_automatic_capture`, a run handle and the blocking client's calls.

Both failures are `Error` variants, not `Error::Api`, and neither is retryable.
The file ingest helpers return them inside `Error::Ingest`; read its `source`.

| Variant                               | Category     | Meaning                                                    |
| ------------------------------------- | ------------ | ---------------------------------------------------------- |
| `Error::SessionProtectionUnavailable` | `Dependency` | An answer was withheld, or an automatic call had no store. |
| `Error::AutomaticCaptureSuppressed`   | `Input`      | An automatic call, or a resend of one, was refused.        |

## Request and response types

Public request, response and API error structs are `#[non_exhaustive]`.
Create requests with `new`, then chain the options you need:

```rust
let request = SearchRequest::new("when do we deploy")
    .top_k(10)
    .tags(["deployment"])
    .search_mode("hybrid");
let hits = bot.search(request).await?;
```

Each option method returns the request, ready to pass to `Client`. Repeating a
method replaces its value. String methods accept borrowed or owned strings;
`tags` accepts an iterator of either. Public fields remain writable, including
setting an option to `None` to omit it.

Read response fields directly, or include `..` when destructuring. `Error` is
also non-exhaustive: include a fallback arm when matching it. Match
`Error::Protocol { status, source, .. }`. Error codes and categories are strings.

Response decoding ignores unknown JSON fields. Optional fields use `Option<T>`
or documented defaults. Missing required response fields produce
`Error::Protocol`.
Rows that support field projection use optional fields throughout: omitted
fields remain `None`, and nullable fields retain omission, null and value.
Fields marked `repr=False` by the server are excluded from Rust `Debug` output.

## Generated contracts

Every registered operation has generated request and response types,
async methods and blocking methods. Method names replace dots with
underscores: `memory.pin` becomes `memory_pin`, and `task.create` becomes
`task_create`. Every method accepts its typed request and also provides a
`*_with_options` variant.

A deployment with mirrored sources on answers `knowledge.source.live` and the
`knowledge.source.worker_*` methods `denied`, and a session-content operation
such as `memory.set` with 409 `SESSION_PROTECTION_REQUIRED`, to a client that
sends no declaration. A client built with `.session_protection(store)` and
`.declare_session_protection(true)` sends it; see
[Session protection](#session-protection).

The memory facade preserves its public request and response types, and offers
key-only reads and deletes. It shares the transport with the generated methods:

| Method             | Operation          | Request                |
| ------------------ | ------------------ | ---------------------- |
| `set`              | `memory.set`       | `SetRequest`           |
| `get`              | `memory.get`       | key string             |
| `search`           | `memory.search`    | `SearchRequest`        |
| `delete`           | `memory.delete`    | key string             |
| `context_pack`     | `context.pack`     | `ContextPackInput`     |
| `knowledge_add`    | `knowledge.add`    | `KnowledgeAddInput`    |
| `knowledge_get`    | `knowledge.get`    | `KnowledgeGetInput`    |
| `knowledge_search` | `knowledge.search` | `KnowledgeSearchInput` |
| `health`           | `ops.health`       | `OpsHealthInput`       |
| `capabilities`     | `ops.capabilities` | `OpsCapabilitiesInput` |

`memory_set(MemorySetInput)`, `memory_get(MemoryGetInput)`,
`memory_search(MemorySearchInput)` and `memory_delete(MemoryDeleteInput)` expose
the full wire contracts. They return the matching `Memory*Output` types.
The facade's `set`, `get`, `search` and `delete` retain `SetResponse`,
`GetResponse`, `SearchResponse` and `DeleteResponse`.
Every generated request has `send(&client, CallOptions)` and uses the same transport.
Every method also has a `*_with_options` variant. Context and knowledge constructors
omit bound identity arguments; for example, `ContextPackInput::new().query("task")`
and `KnowledgeAddInput::new("urn:guide", "Guide text")`.

```rust
use clickhouse_loom::{CallOptions, MemoryGetInput};

# async fn example(client: clickhouse_loom::Client) -> Result<(), clickhouse_loom::CallFailure> {
let memory = MemoryGetInput::new("preference")
    .fields(["value", "tags"])
    .follow(true)
    .send(&client, CallOptions::default())
    .await?;
println!("{:?}", memory.data.found);
# Ok(())
# }
```

Nullable generated request fields use `Option<Option<T>>`. `None` omits the field,
`Some(None)` sends null and `Some(Some(value))` sends a value. Value setters keep
their plain argument types; `<field>_null()` sends null explicitly.
For example, `.ttl_seconds(60)` sends a number and `.ttl_seconds_null()` sends null.
Nonnullable options reject null during decoding.

`CollectionDeleteInput::new("target-collection")` requires the namespace to
purge. The client preserves this target regardless of its bound namespace.
`memory.list` uses bound agent, user and session values only for omitted
filters; explicit values and wildcards survive.

Projected responses preserve field presence: `MemoryGetOutput.pinned` is
`Option<bool>`. Unprojected responses follow server defaults:
`MemorySearchHit.version` and `namespace` default to zero and an empty string.
`MemorySearchOutput.embedding_model` is required; `retrieval_risk` defaults to
`"abstain"` and `term_leg` to `"off"`. Unbounded integer fields use `Integer`.

The memory facade keeps its own decoding contract: `GetResponse.pinned`,
`SearchHit.version` and `SearchHit.namespace` are optional. `SearchResponse`
does not require `embedding_model`, and missing `retrieval_risk` and `term_leg`
decode as empty strings. `SetRequest.ttl_seconds` remains `Option<i64>`;
use `MemorySetInput` to send an explicit null or other full wire fields.

Maintainers regenerate from the repository root with Python dependencies and
`rustfmt` installed:

```bash
python scripts/codegen/sdk_rust_gen.py
python scripts/codegen/sdk_rust_gen.py --check
python scripts/codegen/sdk_rust_gen.py --fixtures
python scripts/codegen/sdk_rust_gen.py --fixtures --check
```

The source SDK contains the generated Rust files and needs no Python runtime.

## Results and errors

`get` returns `GetResponse` with `found=false` for an absent memory.
`delete` returns `DeleteResponse` with `tombstoned=false` when nothing was deleted.
Deletion writes a tombstone; it is not a physical erasure.
`set` can merge with an existing memory: check `noop` and `merged_into_key`
before assuming the requested key holds a row. Versions use `u64`.

Search hits preserve source, chunk parent keys, attribution, provenance, ranking
and usage fields. Use a chunk's `parent_memory_key` to fetch or credit its parent.
Check `SearchResponse.abstain`, `abstain_code`, `retrieval_risk`, `degraded` and
`pending_extraction` before treating the hits as an answer. Pending extraction
means an empty response may precede a completed save. `reinforcement` is `None`
when recall credit was not disclosed. An omitted risk label is empty in
`SearchResponse` and defaults to `"abstain"` in the generated `MemorySearchOutput`.

`SearchHit.agent` names the row's writer. For governed definitions, inspect
`SearchHit.governed` and `SearchResponse.term_leg`; `retrieval_risk` describes the
other hits.

```rust
use clickhouse_loom::Error;

match bot.get("deploy_window").await {
    Err(Error::Api(error)) => {
        eprintln!("{} {} {:?} {}", error.status, error.code, error.kind(), error.category());
    }
    Err(error) => eprintln!("{error}"),
    Ok(memory) => println!("found={}", memory.found),
}
```

API errors preserve the server's code, message, optional category and
retryable flag, retry hints, request ID and raw detail. Unknown error codes and
categories remain strings in those fields. An error response without a JSON
body still carries the HTTP status. `Error::Transport` reports HTTP transport
failures; `Error::Protocol` reports an invalid successful response.

`ApiError::kind` is the typed class of an API error. A known code picks it;
otherwise the HTTP status does: 400 and 422 are `Validation`, 401 and 403
`Auth`, 404 `NotFound`, and 409 and 412 `PreconditionFailed`. HTTP 429 is
always `RateLimited`. HTTP 5xx is `BackendUnavailable` unless the code is
`IDEMPOTENT_IN_PROGRESS`. If neither the code nor the status supplies a kind,
`kind()` returns `Other`; inspect `code` for more detail.

`Error::category` and `Error::retryable` give the class in effect: the category
and flag the server declared, else the SDK's own class. By status alone, 401
and 403 are `Auth`; 408 and 429 are `Capacity` and retryable; 502, 503 and 504
are `Dependency` and retryable; any other 5xx is `Internal` and any other
status `Input`, neither retryable. A code the SDK never retries, such as
`ANALYSIS_UNAVAILABLE` or `PUBLICATION_PENDING`, keeps its own category and is
never retryable. A 5xx on an operation that is not declared idempotent is not
retryable when its body names no flag, since the call may have written;
`AUTH_UNAVAILABLE` shows that nothing ran. A transport failure is
`Dependency`: retryable when the server was never reached, otherwise not, since
the call may have run. An invalid response is `Internal`.

A `PreconditionFailed` can carry the live row's hash in `current_sha256()`.
Use it to check which revision the server rejected the request against. For a definition's approval,
show the current text again and never resend the hash unseen. A `WrongCell`
answer names the `org` and the `cell` to call instead; `cell` is empty when the
server does not know it.

## Per-call options and metadata

The `*_with_options` methods take `CallOptions` and return
`Result<CallResult<T>, CallFailure>`. Methods without options return the typed
response and `Error`.

```rust
use clickhouse_loom::{CallOptions, RetryPolicy};
use std::time::Duration;

let options = CallOptions::default()
    .timeout(Duration::from_secs(5))
    .retry(RetryPolicy::disabled())
    .request_id("recall-1");
match bot.get_with_options("deploy_window", options).await {
    Ok(result) => println!("found={} rid={} attempts={}",
        result.data.found, result.metadata.request_id, result.metadata.attempts),
    Err(failure) => {
        if let Some(meta) = &failure.metadata {
            eprintln!("rid={} status={:?} attempts={}",
                meta.request_id, meta.status, meta.attempts);
        }
        eprintln!("{}", failure.error);
    }
}
```

Options override one call and leave the client's defaults intact. Timeout covers
each HTTP attempt, including its response body; it can exceed the client timeout.
Retries and 429 pacing reuse the call's request ID and write key. Disabling retries
leaves pacing enabled; configure pacing on the client.

Use `.idempotency_key("logical-write")` on a declared idempotent write to resubmit
the same operation and payload with the same key. Set, delete, knowledge add and
health generate a fresh key per logical call when none is supplied. Read-only,
nonidempotent and unknown operations reject explicit write keys.
Request IDs must contain 1–64 letters, digits, dots,
underscores or hyphens; write keys must contain visible ASCII characters.
Invalid options fail before dispatch.

`CallMetadata` contains the sent and echoed request IDs, optional HTTP status,
schema version, app duration from Server-Timing, rate-limit headers, hint headers
and the total number of HTTP attempts, including pacing rounds. It describes the
final attempt. Missing or invalid headers stay absent. Without an echoed ID,
`request_id` is the sent ID.

`CallMetadata` also contains the answer's `degraded` and `ignored_args` notes:
the fallbacks the answer was served from, and the request fields the server
served the call without. Both are read from the body of a 2xx answer of any
operation that is returned or fails as not applied, and are empty otherwise.
Methods without options return the response alone: call the `*_with_options`
method or `send` to read the notes. Routes outside the op registry carry none.

A 2xx answer that shows the server did not apply a request field the operation
checks returns `Error::NotApplied { op, fields, stored }` in place of the
response, and its `CallFailure` metadata keeps the notes. A server a release
behind answers a call whose field it does not know without that field: it names
the field in `ignored_args`, or answers without the field only a server that
applied it sends. `fields` names the fields in the operation's order; `stored`
is true when a write was stored without them, so sending it again writes it
again. The error is `Dependency`, retryable only when nothing was stored. For an
operation whose checked fields include `audience`, an answer that does not echo
the audience the request sent is not applied either.

`CallFailure.error` preserves the original `Error` classification and source.
Its metadata is absent for validation and encoding failures. A network failure
before response headers has `status=None`; an interrupted response body retains
the received headers. The final attempt never inherits an earlier response's
metadata.

## Retries and logging

Operation policies come from the full server registry. A 429 is paced on
every operation: the server answers it before running anything. Other retries
after dispatch require declared idempotence, for HTTP status retries and
incomplete responses, unless the answer shows nothing ran. HTTP 408 and
`AUTH_UNAVAILABLE` are retried on any operation. `RetryTimeouts::Always` does
not enable nonidempotent operations.

Calls do not follow redirects. An op call, `request_json`, a file upload or a
file download answered with status 301, 302, 303, 307 or 308 returns
`Error::Api` with that status, one fixed message that names `base_url`, the
code `HTTP_ERROR` and `retryable` false. No code, category, retry hint or
detail is read from that response's body, and no part of the body or of the
`Location` header is in the error. Retry and pacing defaults are:

- Up to 3 attempts on connection failures, HTTP 408 and HTTP 500–599.
  For a nonidempotent operation, only HTTP 408 and `AUTH_UNAVAILABLE`
  qualify for status retries under this budget.
  Configuration errors and the SDK's excluded error codes stop retries;
  `retryable=false` alone does not stop a status retry.
- Exponential backoff starts at 100 ms, doubles to a 5 second ceiling, and uses
  jitter in the range 0.75–1.25 times the delay. A valid `Retry-After` of up to
  60 seconds replaces backoff. Headers take precedence over `detail.retry_after_s`;
  numeric seconds and HTTP dates are accepted.
- Declared idempotent writes generate one UUID idempotency key per call and reuse it
  across retries and pacing. Timeouts and incomplete responses retry these
  writes by default. `get` and `search` do not retry those failures by default.
- Pacing is enabled separately from retries. On a 429, the client waits for the
  server's hint if it fits the remaining sleep budget (15 seconds per call by
  default). Missing or invalid hints use 1 second. A zero hint or a wait
  beyond the remaining budget returns the 429 without resending.
  Each pacing round starts a fresh retry budget. Recorded `X-RateLimit-*`
  headers can also delay a subsequent call to the same operation.

Configure retries through `RetryPolicy::default()` and its public fields:

```rust
use clickhouse_loom::{Client, RetryPolicy, RetryTimeouts};
use std::time::Duration;

let mut retry = RetryPolicy::default();
retry.max_attempts = 4;
retry.total_backoff_budget = Some(Duration::from_secs(3));
retry.retry_timeouts = RetryTimeouts::Never;
let bot = Client::builder("dev", "local", "my-agent")
    .retry(retry)
    .ratelimit_max_wait(Duration::from_secs(5))
    .build()?;

// An override clone shares connections and rate state, keeping the original policy.
let once = bot.with_retry(RetryPolicy::disabled())?;
let memory = once.get("deploy_window").await?;
```

`RetryPolicy` also exposes `backoff`, `backoff_max`, `backoff_jitter`, `statuses`,
`retry_connection_errors`, `respect_retry_after` and `max_retry_after`.
`RetryTimeouts::Always` explicitly allows read retries after incomplete responses.
Policies are validated on `build` and `with_retry`. `None` for
`total_backoff_budget` means no total backoff limit.
To disable both automatic retries and 429 waiting, use
`.retry(RetryPolicy::disabled()).pacing(false)`.

The SDK logs through the `log` facade under the `clickhouse_loom` target:
completed calls at INFO, retries and rate-limit waits at WARN, final failures at
ERROR and attempts at DEBUG. Your application's logging configuration routes
these records. Records contain the operation or route, request ID, attempts
and timing. Tokens, request bodies, server addresses and server error text are
not logged. Every operation call carries SDK identity headers, `X-Request-Id`
and a cumulative `X-Loom-Retry-Count` starting at 0.

A final transport failure may follow a committed write. An independent call
generates a different idempotency key; read the result before submitting it again.
`Client` is `Clone`, `Send` and `Sync`. Clones share the HTTP connection pool
and rate state and can make concurrent calls. The SDK negotiates HTTP/2 over
ALPN for `https` connections and falls back to
HTTP/1.1. Plain `http` uses HTTP/1.1. Dropping a call future or applying an
external timeout stops requests, retry sleeps and pacing sleeps in that future.
There are no detached retry tasks. Cancellation does not roll back a write or
guarantee the server stops processing it.

## Generic calls

`Client::call<T>` accepts a dotted operation name, a serializable object and
`CallOptions`. Every registered operation has a generated response type;
generic calls also accept `serde_json::Value`:

```rust
use clickhouse_loom::CallOptions;
use serde_json::{json, Value};

let result = bot.call::<Value>(
    "memory.pin",
    &json!({"memory_key": "deploy_window", "value": "Deploy on weekdays"}),
    CallOptions::default(),
).await?;
println!("{} attempts={}", result.data, result.metadata.attempts);
```

Known operations use generated identity and retry policies.
Bound org, write scope and authorship override their declared request fields.
Namespace operations preserve explicit targets and default omitted required
namespaces to the client's namespace. Collection creation can leave its name
to the server; collection deletion requires an explicit target.
Nullable namespace filters, including cost and audit rollups, preserve explicit
values, null and omission. Memory row selectors preserve explicit agent, user,
session and run values, with client defaults for omitted personal-view fields.
Promotion and verification select the requested source identity. Conversation
update, delete, compact and unsave calls preserve explicit targets and default
omitted target fields to the client identity.
`memory.recall` and `memory.brief` default only their required agent; optional
filters use server defaults. `code.grep` omits `include_body` unless supplied,
so the server chooses its default from `mode`. Unknown operations receive
bound org and namespace only. They retry connection failures before dispatch
and an answer that shows nothing ran (HTTP 408, `AUTH_UNAVAILABLE`); a 429 is
paced. They do not retry other HTTP errors, timeouts or incomplete responses.
The server validates fields and authorizes every operation.

## Routes outside the op registry

The SDK provides `request` and `request_json` for
routes outside the registry, such as `/v1/whoami`,
`/v1/me/service_accounts.create` and `/v1/knowledge.upload`:

```rust
use clickhouse_loom::RouteRequest;
use serde_json::{json, Value};

let me: Value = bot.request_json(RouteRequest::get("/v1/whoami")).await?;
let chosen: Value = bot
    .request_json(RouteRequest::post("/v1/me/set-default-namespace").json(&json!({"namespace": "eng"})))
    .await?;
let stored: Value = bot
    .request_json(
        RouteRequest::post("/v1/knowledge.upload")
            .query("org", "dev")
            .query("namespace", "local")
            .query("filename", "guide.pdf")
            .query("content_type", "application/pdf")
            .bytes("application/pdf", std::fs::read("guide.pdf")?),
    )
    .await?;
```

`RouteRequest::new` takes any `Method`; `get`, `post` and `delete` name the
common ones. The path starts with `/` and is resolved on the server the client
is bound to. `json` sends a serializable body and `bytes` sends raw bytes with
their media type as the `Content-Type` header; each replaces the body set
before it. The body and query go out as given: no bound identity is added, and
a route takes the org, namespace and other fields it needs from them.

`request` returns the whole response of a status below 400 with its status and
headers; a redirect is returned, not followed, and is not the `Error::Api` an
op call makes of one. A status of 400 or higher is `Error::Api`.
`request_json` decodes the body of a 2xx response as the requested type; an
empty body decodes as an empty object and an invalid one is `Error::Protocol`.
Every other status is `Error::Api`, which for a redirect holds the fixed
message described under [Retries and logging](#retries-and-logging). On a 429,
the SDK resends after the server's hint and within the client's pacing budget.
On a 401, it can resend once with a changed token as described in
[Authentication](#authentication). The HTTP transport does not retry requests. A refused HTTP/2 stream
returns `Error::Transport`.

`request_with_options` and `request_json_with_options` accept `CallOptions`
and return `CallResult` or `CallFailure`. Only `timeout` and `request_id`
apply; a write key is refused. The blocking client provides the same four
methods without `.await`.

## Capability probe

`probe` fetches `ops.capabilities` on each call and compares the operations and
request fields your application needs:

```rust
use clickhouse_loom::{Client, ProbeRequest};

# async fn example(bot: Client) -> Result<(), clickhouse_loom::Error> {
let report = bot
    .probe(
        ProbeRequest::new()
            .ops(["memory.set", "memory.search"])
            .fields("memory.set", ["tags"]),
    )
    .await?;
println!("build={} schema={} ok={}", report.build_commit, report.schema_version, report.ok);
println!("missing operations: {:?}", report.missing_ops);
println!("missing request fields: {:?}", report.missing_fields);
println!("unknown to SDK: {:?}", report.unknown_to_sdk);
# Ok(())
# }
```

Missing capabilities return a report with `ok = false`. HTTP, transport and
response decoding failures return an error. `unknown_to_sdk` lists server
operations absent from the SDK's generated registry, sorted by name; these do
not make `ok` false. Missing operation and field lists preserve the requested
order and duplicates; the field map sorts operation names. An absent operation
makes all its requested fields missing.
An empty request returns `ok = true`.

`probe_with_options` accepts `CallOptions` and returns `CallResult<ProbeReport>`
with the capability response's metadata. The blocking client provides the same
methods without `.await`.

## Blocking calls

Enable the feature in the consuming application:

```bash
cargo add clickhouse-loom --features blocking
```

```rust
use clickhouse_loom::{blocking::Client, ProbeRequest};

let bot = Client::builder("dev", "local", "my-agent").build()?;
let report = bot.probe(ProbeRequest::new().ops(["memory.set", "memory.search"]))?;
println!("schema={} ok={}", report.schema_version, report.ok);
```

The blocking client owns a dedicated runtime thread and reuses the async
transport's wire contracts, retry rules and metadata. Clones share that thread
and connection pool and can call concurrently from separate OS threads.
The last clone joins the worker when dropped. `with_retry` changes only the
clone's policy; call-level retry options take precedence.

Construction and destruction are allowed inside Tokio, but blocking calls return
`Error::Configuration` on threads entered into a Tokio runtime, including
`spawn_blocking` closures. Use the async client there or call from a separate
OS thread. The default async feature set does not include the blocking client.

## Agent workflows

- **Ingest a local file.** Call `knowledge_start_file_ingest` to upload and
  submit the file. Save the returned ingestion ID before calling
  `knowledge_wait_for_ingest`, so a later process can resume waiting without
  resubmitting the file.
- **Stream an answer.** Use `client.assistant().stream(...)` for async
  events, or the blocking client's assistant stream for a synchronous
  iterator.
- **Record one run.** Start with `client.start_run(...)`, use the handle's
  bound client for the work, and finish the run explicitly. A run labels
  calls without narrowing search to the run.
- **Authenticate a workload.** Pass `MachineLogin` as the credential provider
  to exchange a workload identity for a Loom token without a stored user login.
- **Expose tools to a model.** Use `tool_definitions` to supply tool schemas
  to the model and `client.tools()` to dispatch its calls through the
  configured client.

## Examples

The [examples guide](examples/README.md) covers configuration, prerequisites,
the call sequence, output and cleanup for each program:

| Example                                                               | Demonstrates                                                                             |
| --------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| [memory.rs](examples/memory.rs)                                       | Save → read → lexical search → delete → confirm absence                                  |
| [operations.rs](examples/operations.rs)                               | Async memory, knowledge and context calls, per-call options, metadata and request `send` |
| [blocking.rs](examples/blocking.rs)                                   | The memory, knowledge and context flow with the blocking client                          |
| [renew_login.rs](examples/renew_login.rs)                             | Read memory using a stored login profile and its renewal credentials                     |
| [ingest_file.rs](examples/ingest_file.rs)                             | Submit a local file, save the ingestion ID and wait for the job                          |
| [assistant_stream.rs](examples/assistant_stream.rs)                   | Read assistant events from an async stream                                               |
| [assistant_stream_blocking.rs](examples/assistant_stream_blocking.rs) | Read assistant events from a blocking iterator                                           |
| [workload_auth.rs](examples/workload_auth.rs)                         | Read memory with workload identity credentials                                           |
| [agent_memory.rs](examples/agent_memory.rs)                           | Travel recall and grounded answers                                                       |
| [document_search.rs](examples/document_search.rs)                     | Document citations and off-topic abstention                                              |
| [code_lookup.rs](examples/code_lookup.rs)                             | Selected code lookup with bounded evidence                                               |
| [fact_document_evidence.rs](examples/fact_document_evidence.rs)       | Identity-checked fact and document section reads                                         |
| [multi_agent_handoff.rs](examples/multi_agent_handoff.rs)             | Task leases, result receipts and writer provenance                                       |
| [support_agent_memory.rs](examples/support_agent_memory.rs)           | Customer isolation, revision and erasure                                                 |
| [software_factory_memory.rs](examples/software_factory_memory.rs)     | Derived source note and review-agent source recheck                                      |

These seven scenarios correspond to the portable Python examples. The
[parity table](examples/README.md#python-scenario-parity) also documents the
Python-only Pipecat adapter and each scenario's credentials and provider needs.

Run from a Loom checkout's repository root after setting the server address,
token, org and namespace as described in the guide:

```bash
cargo run --manifest-path sdk/rust/Cargo.toml --example memory
cargo run --manifest-path sdk/rust/Cargo.toml --example operations
cargo run --manifest-path sdk/rust/Cargo.toml --features blocking --example blocking
```

## Tests

From `sdk/rust`:

```bash
cargo fmt --check
CARGO_RESOLVER_INCOMPATIBLE_RUST_VERSIONS=fallback cargo generate-lockfile
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
RUSTDOCFLAGS="-D warnings" cargo doc --locked --no-deps
cargo package --locked
cargo test --locked --features blocking
cargo clippy --locked --all-targets --features blocking -- -D warnings
RUSTDOCFLAGS="-D warnings" cargo doc --locked --no-deps --features blocking
cargo package --locked --features blocking
```

CI runs both feature configurations on Rust 1.85.1 and stable and compares the packaged license
with the repository license. Unit and HTTP fixture tests cover response compatibility
without requiring Loom or a database.
Generated contract tests decode every operation's request and response and compare
response defaults with the server schema. HTTP tests check run targets, recall
filters and write authorship in both client configurations.
The session protection vector test reads `sdk/testdata/session_protection_vectors.json`,
which every Loom client shares, and the sign-in command test reads
`sdk/testdata/sign_in_commands.json`, which the Python, TypeScript, Go and Rust clients
share, so the tests run from a repository checkout.

The authenticated integration job runs `tests/live.rs` against a disposable
Loom tenant. It checks memory persistence through the legacy and full wire APIs,
namespace configuration, idempotency replay, and scope authorization. The test is
ignored in ordinary Cargo runs. With an isolated authenticated server and its
ClickHouse configured, run from the repository root:

```bash
.venv/bin/python -m pytest -q tests/integration/_rust_sdk_ci.py
```

The Python fixture mints the test's scoped tokens and runs the live Cargo test.

The resolver setting selects dependencies compatible with your Rust version.
A consuming application controls its own dependency lockfile.

## License

Apache-2.0. See [LICENSE](LICENSE).
