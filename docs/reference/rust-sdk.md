# Rust SDK

The `clickhouse-loom` crate provides typed async and blocking calls for every
registered Loom operation. It connects to a separately deployed server; see the
[quickstart](../getting-started/quickstart.md) for a local installation or the
[deployment guide](../operations/deployment.md) for a team server.

## Install

Add the crate to your application:

```bash
cargo add clickhouse-loom
```

Import it as `clickhouse_loom`. Use the current stable Rust toolchain for
crates.io installation. The SDK source supports Rust 1.85+, but resolved
dependencies can require a newer toolchain. The library leaves dependency locking
to the application; commit your application's `Cargo.lock`.

HTTPS connections negotiate HTTP/2 over ALPN, with a fallback to HTTP/1.1.
Plain HTTP uses HTTP/1.1.
The SDK has its own version in the
[crate manifest](https://github.com/ClickHouse/loom/blob/main/sdk/rust/Cargo.toml).
See the [operation reference](operations.md) for the server's current contracts. The
server does not gate on the SDK's version, but an op it removed answers as unknown:
`decision.chain` is removed, so an older crate's `decision_chain` fails with a 404 API
error against a server without it; upgrade to a crate that has `memory_chain` and call
it instead. A crate whose upstream change-kind enum has no `Unknown` variant also
returns `Error::Protocol` for an answer that carries an upstream change of kind
`refuted`, `set_aside` or `reinstated`, and one whose `OpsIncidentKind` has no
`Unknown` variant returns it for an `ops.incidents` answer that lists a
`source_contract` incident: upgrade it together with the server.

## Save and read memory

For the local single-user server, org `dev` and namespace `local` match the
quickstart. For unauthenticated requests, no environment token, matching stored
login or legacy token may be present. This async example uses the application's
existing Tokio runtime with `macros` and `rt-multi-thread` enabled:

```rust
use clickhouse_loom::{Client, SearchRequest, SetRequest};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let client = Client::builder("dev", "local", "rust-agent")
        .base_url("http://localhost:7777")
        .build()?;
    let saved = client.set(
        SetRequest::new("deploy_window", "Deploy Tue/Thu")
            .tags(["deployment"])
            .ttl_seconds(300),
    ).await?;
    println!("saved={:?}", saved);
    let memory = client.get("deploy_window").await?;
    println!("found={} value={}", memory.found, memory.value);
    let hits = client.search(
        SearchRequest::new("when do we deploy")
            .agent_id("rust-agent")
            .namespace_scope("this")
            .top_k(5),
    ).await?;
    println!("abstain={} hits={}", hits.abstain, hits.results.len());
    client.delete("deploy_window").await?;
    Ok(())
}
```

A save can merge with an existing memory: inspect `noop` and `merged_into_key`
before assuming the requested key holds the saved row. A missing key returns
`found=false`. Deletion writes a tombstone; use the
[erasure operations](operations.md) when physical erasure is required.
Check search abstention, retrieval risk, degradation and pending extraction
before using results as evidence.

## Configure a team connection

Obtain a writer token for your org and namespace through **Settings → Tokens**
or your operator. The builder reads `LOOM_BASE_URL` and `LOOM_API_KEY` when no
explicit server or credential source takes precedence:

```rust
use clickhouse_loom::Client;

let client = Client::builder("my-org", "my-namespace", "rust-agent")
    .user_id("service-user")
    .session_id("session-1")
    .build()?;
```

Set those environment variables in the process that runs your application.
A nonempty `.api_key(...)` overrides `LOOM_API_KEY`. You can also use a stored
login:

```bash
loom login --profile team
```

```rust
use clickhouse_loom::Client;

let client = Client::builder("my-org", "my-namespace", "rust-agent")
    .profile("team")
    .build()?;
let memory = client.get("preference").await?;
println!("found={}", memory.found);
```

The profile supplies its server and rotating tokens. `.credential_provider(...)`
accepts application-owned credentials. Configure only one explicit credential
source.

Without an explicit source or a nonempty `LOOM_API_KEY`, the SDK looks for the
`LOOM_PROFILE` profile (default `default`) matching the selected server, then
the legacy token file. `.api_key("")` and empty environment values do not turn
off this discovery. No resolved credential means no Authorization header.
An explicit `.base_url(...)` wins over a profile or provider's server, but must
match its binding. Otherwise that server takes precedence over `LOOM_BASE_URL`;
the default remains `http://localhost:7777`.

Stored login renews an access token when it has at most 60 seconds left. If
renewal is temporarily unavailable, an unexpired token that has not been rejected
can still be used; otherwise, the call returns retryable `Error::Credentials`.
A revoked refresh token requires `loom login` again. A credential error that
tells you to sign in names the whole command in its text, such as
`loom login --server https://loom.example.com --profile team`: the login's
server and profile. A profile that cannot be read when the client is built names
the address given to `.base_url(...)`, else the profile alone, and
`<server-url>` stands for an address the client does not accept or that holds
an `@`. Match on the error variant, not on the text. On HTTP 401, the SDK asks
the provider to replace the rejected token and resends once only if it changed.
After an attempt that may have run, a token for another principal, or one whose
principal the SDK cannot read, ends the call with that attempt's error, since the
server replays a key only to its principal; an operation the server keeps no
answer of (a read, or one of kind `idempotent, no replay`) is resent.
Fixed API keys are not refreshed. These rules apply to both clients and to routes
outside the op registry. See the
[authentication contract](https://github.com/ClickHouse/loom/blob/main/sdk/rust/README.md#authentication)
for credential precedence and renewal failures.
`LOOM_ORG` and `LOOM_NAMESPACE` are example conventions, not variables read by
the client builder.

Org and the addressed namespace remain bound to the client. Bound identity
fills declared caller and authorship fields. Reads with explicit row selectors
and recall filters preserve those selectors. Search defaults to agent `"*"`
and omits user, session and namespace-scope filters; the server chooses its
default scope. Filter explicitly with request option methods.
`memory.list` defaults omitted agent, user and session filters to the client
identity. Collection deletion requires an explicit target namespace and
preserves it. A bound run labels reads through `X-Loom-Run-Id`; operations that
address a target run preserve the requested run ID.

## Generated requests

Method names replace dots with underscores: `memory.pin` becomes `memory_pin`.
Generated request and response structs cover the full wire contract.
The memory facade also offers `set`, key-only `get` and `delete`, and `search`.

```rust
use clickhouse_loom::{CallOptions, MemoryGetInput};

let result = MemoryGetInput::new("deploy_window")
    .fields(["value", "tags"])
    .follow(true)
    .send(&client, CallOptions::default())
    .await?;
println!("found={:?}", result.data.found);
```

Requests use `new` for required arguments and chain option methods. Public
fields remain writable. Options are sent only when present; zero, false and
empty collections remain values. Nullable options use `Option<Option<T>>`:
`None` omits the field, `Some(None)` sends null and `Some(Some(value))` sends
a value. A `<field>_null()` method sends null explicitly.

Public wire structs and `Error` are non-exhaustive. Use constructors for
requests and `..` when destructuring responses. Unknown response fields are
ignored; missing required fields return `Error::Protocol`. A response enum
value the crate does not know returns `Error::Protocol` too, unless the enum has
an `Unknown` variant, which reads it. Projected responses
preserve omitted fields as `None`.

The SDK also provides `Client::call<T>` for dotted operation names and JSON
objects. Known operations retain generated identity and retry policies.
Unknown operations receive bound org and namespace. The retry policy can resend
them after connection failures before dispatch or responses proving the handler
never ran, such as HTTP 408 or `AUTH_UNAVAILABLE`. The server authorizes every call.

## Routes outside the op registry

Both clients provide `request` and `request_json` for routes
outside the operation registry, such as `/v1/whoami` and `/v1/knowledge.upload`.
A `RouteRequest` carries the method,
a path on the server the client is bound to, query parameters and a JSON or raw
body, all sent as given:

```rust
use clickhouse_loom::RouteRequest;
use serde_json::{json, Value};

let chosen: Value = client
    .request_json(RouteRequest::post("/v1/me/set-default-namespace").json(&json!({"namespace": "eng"})))
    .await?;
```

`request` returns the status, headers and bytes of a response below 400, and a
status of 400 or higher is `Error::Api`. `request_json` decodes the body of a
2xx response as the requested type, and every other status is `Error::Api`.
The SDK resends on a 429 after the server's hint and
within the client's pacing budget. A refused HTTP/2 stream returns
`Error::Transport` without a retry. See the
[route contract](https://github.com/ClickHouse/loom/blob/main/sdk/rust/README.md#routes-outside-the-op-registry).

## Call options, errors and retries

Methods return typed responses and `Error`. Their `*_with_options` variants,
and request `send`, return `CallResult<T>` or `CallFailure`:

```rust
use clickhouse_loom::{CallOptions, RetryPolicy};
use std::time::Duration;

let result = client.get_with_options(
    "deploy_window",
    CallOptions::default()
        .timeout(Duration::from_secs(5))
        .retry(RetryPolicy::disabled())
        .request_id("recall-1"),
).await?;
println!("found={} attempts={}", result.data.found, result.metadata.attempts);
```

`CallMetadata` carries request IDs, HTTP status, schema version, server timing,
rate-limit hints, total attempts and the answer's `degraded` and `ignored_args`
notes. `CallFailure` preserves the error and
available metadata. `Error::Api` retains status, code, category, retry hints and
raw detail. `Error::Transport` reports transport failures; `Error::Protocol`
reports an invalid successful response.

Calls do not follow redirects. An operation call, `request_json`, a file upload
and a file download answer a response with status 301, 302, 303, 307 or 308
with an `Error::Api` that keeps the status and holds one fixed message that
names `base_url`, the code `HTTP_ERROR` and `retryable` false. No code,
category, retry hint or detail is read from that response's body, and no part
of the body or of the `Location` header is in the error. `request` returns the
redirect as a response.

`Error::NotApplied { op, fields, stored }` reports a 2xx answer that shows the
server did not apply a request field the operation checks: a server a release
behind answers a call whose field it does not know without that field, naming it
in `ignored_args` or leaving out the field only a server that applied it sends.
`fields` names the fields in the operation's order, and `stored` is true when a
write was stored without them, so sending it again writes it again. It is
`Dependency`, retryable only when nothing was stored, and its `CallFailure`
metadata keeps the answer's `ignored_args`. For an operation whose checked fields
include `audience`, an answer that does not echo the audience the request sent
is not applied either.

The default timeout is 60 seconds per HTTP attempt, including the response
body. Call options override client defaults for one call. Retries after
dispatch require declared idempotence. Declared idempotent writes reuse one
idempotency key across attempts. A separate call generates a separate key;
after a timeout, read the result before resubmitting a write.

Customize `RetryPolicy` through the client builder's `.retry(...)` or
`CallOptions::retry` for one call. Start with `RetryPolicy::default()` and set
`max_attempts`, backoff, HTTP statuses or timeout policy. By default, each retry
round allows at most three attempts, including the initial request, for connection
failures, HTTP 408 and HTTP 500–599. Backoff starts at 100 ms, doubles to a
five-second ceiling and uses jitter.

`RetryPolicy::disabled()` disables retries. HTTP 429 pacing is configured
separately and starts a fresh retry round after waiting. To disable both:

```rust
use clickhouse_loom::{Client, RetryPolicy};

let client = Client::builder("my-org", "my-namespace", "rust-agent")
    .retry(RetryPolicy::disabled())
    .pacing(false)
    .build()?;
```

See the [SDK retry contract](https://github.com/ClickHouse/loom/blob/main/sdk/rust/README.md#retries-and-logging)
for retry budgets and timeout policies.

Async clients are `Clone`, `Send` and `Sync`; clones share connections and rate
state. Cancelling a future stops its retry and pacing work, but does not undo
a committed write. Logs use the `clickhouse_loom` target through the `log` facade.

## Declare session protection

A deployment with mirrored sources answers a session-content operation such as
`memory.set` or `memory.search` only to a client that declares session
protection. The declaration is a promise that text of a private source reaches
nothing the application sends later on its own; see
[the session rule](../architecture/document-sources.md#the-session-rule).

The client keeps the promise through a store the application supplies.
`SessionProtectionStore` is the durable state of one conversation:

- `read` returns `SessionProtectionState::Clean` or `Protected`. It returns an
  error for a missing, damaged or unreadable state and never reports such a
  state as clean.
- `mark` returns only after the protected state is durably stored. The client
  calls it for every flagged answer and for every answer it cannot check, so it
  succeeds on a state that is already protected.
- The state only moves from clean to protected. The trait has no reset.
- The client calls both methods on Tokio's blocking thread pool, possibly from
  several threads at once, so a store may read a file or a database. The
  client's timeouts bound the HTTP exchange and not the store: a store call that
  does not return holds the client's call that waits for it.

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

`.session_protection(store)` alone sends no declaration, and
`.declare_session_protection(true)` without a store fails `build`. A client
built with both:

- sends `X-Loom-Session-Protection: v1` on every request: operations, file
  routes, raw routes and the assistant's stream;
- marks the store before it returns an answer the server flagged, and before it
  yields the `AssistantEvent::Mirrored` of an assistant stream;
- withholds an answer or a stream event it cannot check, marks the store and
  does not retry: a body that is not one JSON object, a body that is not UTF-8
  or starts with a byte order mark, one whose arrays and objects nest more than
  127 deep, a body that did not arrive whole and a flagged answer whose mark the
  store did not confirm. On the assistant's route these are also an answer that
  is not an event stream, a stream whose body fails while it is read (a read
  timeout, a transport failure, the body limit, a byte that is not UTF-8), a
  body that ends inside an event and an event with empty data;
- marks the store for an answer that ends before it was checked to its end: a
  call or a stream the caller drops once the answer began, a stream past its
  total deadline, and a stream the client stops reading at an event it checked
  (the text limit, an event of a known kind it cannot read). The caller does not
  wait for this mark: the client holds back its own automatic sends at once and
  hands `mark` to the blocking pool or, where no Tokio runtime is entered on the
  thread that drops it, calls `mark` on that thread before the drop returns;
- marks nothing for a stream that ends between events: at `[DONE]`, at the
  server's error event, or where the body ends before `[DONE]`, which returns
  `AssistantStreamError::Incomplete`.

With or without a store, the client decodes an answer whose arrays and objects
nest up to 127 deep, the bound of its JSON decoder, where the other Loom clients
read 512 deep. The depth is bounded while the answer is parsed, so every value
of a key written twice counts. With a store a deeper answer is withheld; without
one, decoding it into a type that keeps the nested value fails with
`Error::Protocol`. An escape for half of a surrogate pair is read as U+FFFD, and
a number of any length keeps its digits as written. A typed `f64` field holds the
double nearest the number's digits, the value the other Loom clients read.

`client.with_automatic_capture()` returns a client for what the application
sends on its own: a hook, a callback, a background flush. Once the store reads
protected or cannot be read, that client refuses to send a session-content
operation, an operation this crate does not know and every route request. On a
client without a store it refuses each of them. A call an agent chose goes
through the client it was made from and is never refused by the store's state.

Match the two failures as `Error` variants, not as `Error::Api`:
`Error::SessionProtectionUnavailable` (category `Dependency`) for a withheld
answer and for an automatic call on a client without a store, and
`Error::AutomaticCaptureSuppressed` (category `Input`) for an automatic call,
or a resend of one, that the client refused to send. Neither is retryable. The
file ingest helpers return them inside `Error::Ingest`; read its `source`.

Use one store for one conversation and give it to every client of that
conversation. Clones share it: `with_retry`, `with_automatic_capture` and a run
handle. The blocking client has the same three methods: `session_protection`
and `declare_session_protection` on its builder, and `with_automatic_capture`.

## Blocking client

Enable the optional feature:

```bash
cargo add clickhouse-loom --features blocking
```

```rust
use clickhouse_loom::blocking::Client;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let client = Client::builder("dev", "local", "rust-agent")
        .base_url("http://localhost:7777")
        .build()?;
    println!("found={}", client.get("deploy_window")?.found);
    Ok(())
}
```

The blocking client owns a runtime thread and offers the same generated
operations, call options and routes outside the operation registry.
Call it from an ordinary OS thread.
Calling from a thread entered into Tokio returns `Error::Configuration`.

## Capabilities and examples

`Client::probe` checks which operations and request fields the server supports.
It reports missing operations, missing request fields and server operations
unknown to the SDK. Probe does not run automatically at
construction; see the
[probe contract](https://github.com/ClickHouse/loom/blob/main/sdk/rust/README.md#capability-probe).

The [examples guide](https://github.com/ClickHouse/loom/blob/main/sdk/rust/examples/README.md)
covers async and blocking memory, document search, code lookup and multi-agent
flows.
