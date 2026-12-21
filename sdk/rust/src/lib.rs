//! Use ClickHouse Loom's memory, knowledge and context operations from Rust.
//!
//! Loom is a self-hosted server for shared long-term AI agent memory, document
//! search and code indexing. [`Client`] provides typed async methods for every
//! registered operation. Method names replace dots with underscores.
//! [`Client::call`] accepts a serializable request and a typed response,
//! including `serde_json::Value`.
//!
//! Identity is bound once on [`Client`]. Calls return typed responses, and
//! [`Error::Api`] preserves the server's error classification. Every error
//! answers [`Error::category`] and [`Error::retryable`] with the server's
//! declaration or the SDK's own class; an API error also has a typed
//! [`ApiError::kind`].
//! An empty org or namespace is left to the server, and a blank agent name
//! is replaced with `sdk-rust:<program>`. [`ClientBuilder::consumer`] names the
//! product behind the calls and is stamped on every body that names none.
//! Search defaults to all agents with no user or session filter. Set filters on
//! [`SearchRequest`] explicitly. Builder identity values apply to declared identity
//! fields; optional reader filters keep the values in the request.
//! The default timeout covers each complete HTTP attempt for 60 seconds.
//! Search hits preserve chunk parent keys and provenance. Check [`SearchResponse`]
//! abstention, degradation and pending extraction before answering from the hits.
//! Calls use the application's Tokio runtime. Cloned clients share a connection pool.
//! [`RetryPolicy`] defaults to three attempts on connection failures, HTTP 408 and
//! 5xx, with exponential backoff. Writes reuse an idempotency key and can retry
//! incomplete responses; reads do not retry those failures by default.
//! 429 pacing has a separate 15 second sleep budget. Use
//! [`ClientBuilder::pacing`] and [`ClientBuilder::retry`] to configure both.
//! [`Client::with_retry`] creates a policy override sharing connections and rate state.
//! Dropping a call future cancels its retries and waits, but cannot undo a write.
//! Logs use the `log` facade without installing a logger or recording payloads.
//! A 429 is paced on every operation. Other retries after dispatch require a
//! known, declared idempotent operation, unless the answer shows nothing ran:
//! HTTP 408 or `AUTH_UNAVAILABLE`. Unknown operations receive bound org and
//! namespace. Operation names must be dotted identifiers.
//!
//! Enable the `blocking` feature for a synchronous client in the `blocking` module.
//! It runs the async transport on a dedicated thread and rejects calls on Tokio
//! runtime threads; use the async client there or call from a separate OS thread.
//!
//! # Capability probe
//!
//! [`Client::probe`] fetches fresh capabilities and reports missing operations
//! and request fields. A mismatch returns [`ProbeReport`] with `ok = false`;
//! HTTP and transport failures return [`Error`].
//!
//! ```
//! use clickhouse_loom::{Client, Error, ProbeRequest};
//!
//! # async fn example(client: Client) -> Result<(), Error> {
//! let report = client.probe(
//!     ProbeRequest::new()
//!         .ops(["memory.set", "memory.search"])
//!         .fields("memory.set", ["tags"]),
//! ).await?;
//! println!("{}: {:?}", report.ok, report.missing_ops);
//! # Ok(())
//! # }
//! ```
//!
//! # What the token may call
//!
//! [`Client::token_claims`] decodes the bearer token's payload without
//! verifying it; the server verifies every call. [`Client::permissions`] pairs
//! the served operations with those claims. [`Client::can_call`] compares
//! the token's claimed role and write scope with the operation's requirement.
//! `None` means the comparison is unavailable.
//!
//! ```
//! # async fn example(client: clickhouse_loom::Client) -> Result<(), clickhouse_loom::Error> {
//! let write_hint = client.can_call("memory.set").await?;
//! let caps = client.permissions(std::time::Duration::ZERO).await?;
//! println!("{} operations, build {}", caps.ops().len(), caps.build_commit);
//! println!("memory.set role hint: {write_hint:?}");
//! # Ok(())
//! # }
//! ```
//!
//! # Guide and mentor
//!
//! [`Client::guide`] returns how to use Loom as Markdown, for the system
//! prompt of an agent that has no plugin to carry it. [`Client::mentor`]
//! returns the store's advice for the bound scope.
//!
//! ```
//! use clickhouse_loom::{Client, MentorGuideInputPart};
//!
//! # async fn example(client: Client) -> Result<(), clickhouse_loom::Error> {
//! let _skill = client.guide(MentorGuideInputPart::All).await?;
//! let brief = client.mentor_with_window(7 * 24 * 3600).await?;
//! println!("{} sessions, {} hints", brief.sessions, brief.hints.len());
//! # Ok(())
//! # }
//! ```
//!
//! # Per-call options and metadata
//!
//! [`CallOptions`] overrides timeout, retry policy and request identifiers for
//! one call. The `*_with_options` methods return [`CallResult`] or [`CallFailure`].
//! Both carry final-attempt metadata; validation failures have no attempt metadata.
//! The original methods return their typed response and [`Error`].
//! [`CallMetadata::degraded`] and [`CallMetadata::ignored_args`] hold the notes of an
//! op answer that is returned or fails with [`Error::NotApplied`], whether or not its
//! output type declares them, and are empty otherwise. [`Error::NotApplied`] is the
//! failure of an answer that shows the server did not apply a request field the
//! operation checks.
//!
//! ```
//! use clickhouse_loom::{CallFailure, CallOptions, Client, RetryPolicy};
//! use std::time::Duration;
//!
//! # async fn example(client: Client) -> Result<(), CallFailure> {
//! let options = CallOptions::default()
//!     .timeout(Duration::from_secs(5))
//!     .retry(RetryPolicy::disabled())
//!     .request_id("recall-1");
//! let result = client.get_with_options("preference", options).await?;
//! assert_eq!(result.metadata.sent_request_id, "recall-1");
//! println!("{} attempts={}", result.metadata.request_id, result.metadata.attempts);
//! for note in &result.metadata.degraded {
//!     println!("degraded: {note}");
//! }
//! # Ok(())
//! # }
//! ```
//!
//! # Fields a server did not apply
//!
//! A server a release behind answers a call whose field it does not know without that
//! field. For the request fields each operation checks (a filter, a guard, a
//! read-back switch), the client then returns [`Error::NotApplied`] in place of the
//! answer: `fields` names them, and `stored` is true when a write was stored without
//! them, so sending it again writes it again. It is retryable only when nothing was
//! stored.
//!
//! ```
//! use clickhouse_loom::{CallOptions, Client, Error};
//! use serde_json::{json, Value};
//!
//! # async fn example(client: Client) {
//! let request = json!({"person_email": "ada@example.com"});
//! match client.call::<Value>("erasure.list", &request, CallOptions::default()).await {
//!     Ok(result) => println!("{}", result.data),
//!     Err(failure) => match &failure.error {
//!         Error::NotApplied { fields, stored, .. } => {
//!             println!("not applied: {} (stored: {stored})", fields.join(", "));
//!         }
//!         other => println!("{other}"),
//!     },
//! }
//! # }
//! ```
//!
//! # Routes outside the op registry
//!
//! [`Client::request`] and [`Client::request_json`] reach the routes the
//! registry does not hold, such as `/v1/whoami` and `/v1/knowledge.upload`.
//! The body and query go out as given. The SDK can wait and resend on a 429.
//! The HTTP transport does not retry requests.
//!
//! ```
//! use clickhouse_loom::{Client, Error, RouteRequest};
//! use serde_json::{json, Value};
//!
//! # async fn example(client: Client) -> Result<(), Error> {
//! let me: Value = client.request_json(RouteRequest::get("/v1/whoami")).await?;
//! let chosen: Value = client
//!     .request_json(
//!         RouteRequest::post("/v1/me/set-default-namespace").json(&json!({"namespace": "eng"})),
//!     )
//!     .await?;
//! let stored: Value = client
//!     .request_json(
//!         RouteRequest::post("/v1/knowledge.upload")
//!             .query("org", "dev")
//!             .query("namespace", "local")
//!             .query("filename", "notes.bin")
//!             .query("content_type", "application/octet-stream")
//!             .bytes("application/octet-stream", vec![0, 1, 2, 3]),
//!     )
//!     .await?;
//! println!("{} {} {}", me["org"], chosen["default_namespace"], stored);
//! # Ok(())
//! # }
//! ```
//!
//! # Session protection
//!
//! A deployment with mirrored sources answers a session-content operation such as
//! `memory.set` only to a client that declares session protection: a promise that
//! text of a private source reaches nothing the application sends later on its own.
//! [`ClientBuilder::session_protection`] takes the application's
//! [`SessionProtectionStore`], and [`ClientBuilder::declare_session_protection`]
//! sends the declaration, which fails `build` without a store. With a store the
//! client marks it before returning an answer the server flagged, and withholds an
//! answer it cannot check with [`Error::SessionProtectionUnavailable`].
//! [`Client::with_automatic_capture`] marks the calls an application sends on its
//! own; they are refused with [`Error::AutomaticCaptureSuppressed`] once the store
//! reads protected.
//!
//! ```
//! use clickhouse_loom::{
//!     Client, Error, SessionProtectionState, SessionProtectionStore, SetRequest,
//! };
//! use std::{fs, io::Write, path::PathBuf};
//!
//! type StoreError = Box<dyn std::error::Error + Send + Sync>;
//!
//! /// A file the application created, holding `clean`, when the conversation began.
//! struct StateFile(PathBuf);
//!
//! impl SessionProtectionStore for StateFile {
//!     fn read(&self) -> Result<SessionProtectionState, StoreError> {
//!         match fs::read_to_string(&self.0)?.as_str() {
//!             "clean" => Ok(SessionProtectionState::Clean),
//!             "protected" => Ok(SessionProtectionState::Protected),
//!             _ => Err("unknown session protection state".into()),
//!         }
//!     }
//!
//!     fn mark(&self) -> Result<(), StoreError> {
//!         // Opened without truncation: a concurrent `read` never sees an empty file.
//!         let mut file = fs::OpenOptions::new().write(true).open(&self.0)?;
//!         file.write_all(b"protected")?;
//!         Ok(file.sync_all()?)
//!     }
//! }
//!
//! # async fn example(state: PathBuf) -> Result<(), Error> {
//! let client = Client::builder("my-org", "my-namespace", "my-agent")
//!     .session_protection(StateFile(state))
//!     .declare_session_protection(true)
//!     .build()?;
//! client.set(SetRequest::new("deploy_window", "Deploy Tue/Thu")).await?;
//! # Ok(())
//! # }
//! ```
//!
//! # Using public types
//!
//! Request, response and API error structs are non-exhaustive.
//! Construct requests with `new`, then set their public options. Destructure responses
//! with `..`. Match errors with a fallback arm and [`Error::Protocol`] with `..`.
//!
//! Response decoding ignores unknown JSON fields. Missing required fields produce
//! [`Error::Protocol`].
//! The memory facade preserves its public types and decoding defaults.
//! Generated methods use full wire contracts such as [`MemorySetInput`] and
//! [`MemoryGetOutput`], without changing [`SetRequest`] or [`GetResponse`].
//!
//! ```
//! use clickhouse_loom::{ApiError, Error, GetResponse, SearchRequest, SetRequest};
//!
//! let mut write = SetRequest::new("preference", "Concise answers");
//! write.tags = Some(vec!["style".into()]);
//! let mut search = SearchRequest::new("answer style");
//! search.top_k = Some(10);
//!
//! fn found(response: GetResponse) -> bool {
//!     let GetResponse { found, .. } = response;
//!     found
//! }
//!
//! fn describe(error: Error) -> String {
//!     match error {
//!         Error::Api(api) => {
//!             let ApiError { code, message, .. } = *api;
//!             format!("{code}: {message}")
//!         }
//!         Error::Protocol { status, .. } => format!("Invalid response: {status}"),
//!         other => other.to_string(),
//!     }
//! }
//! ```
//!
//! Request structs cannot be constructed with a struct literal outside this crate:
//!
//! ```compile_fail,E0639
//! use clickhouse_loom::SearchRequest;
//!
//! let request = SearchRequest {
//!     query: "answer style".into(),
//!     top_k: None,
//!     tags: None,
//!     memory_type: None,
//!     search_mode: None,
//!     agent_id: None,
//!     namespace_scope: None,
//!     user_id: None,
//!     session_id: None,
//! };
//! ```
//!
//! Match [`Error`] with a fallback arm:
//!
//! ```compile_fail,E0004
//! use clickhouse_loom::Error;
//!
//! fn describe(error: Error) -> String {
//!     match error {
//!         Error::Configuration(message) | Error::Input(message) => message,
//!         Error::Transport(source) => source.to_string(),
//!         Error::Protocol { source, .. } => source.to_string(),
//!         Error::Api(api) => api.to_string(),
//!     }
//! }
//! ```
//!
//! Destructure [`Error::Protocol`] with `..`:
//!
//! ```compile_fail,E0638
//! use clickhouse_loom::Error;
//!
//! fn describe(error: Error) -> String {
//!     match error {
//!         Error::Protocol { status, source } => format!("{status}: {source}"),
//!         other => other.to_string(),
//!     }
//! }
//! ```

mod assistant;
mod auth;
mod call;
mod capabilities;
mod client;
mod credentials;
mod credentials_lock;
mod error;
mod knowledge_files;
mod knowledge_path;
mod machine;
mod models;
mod not_applied;
mod operations;
mod retry;
mod routes;
mod run;
mod session_protection;
mod token;
mod tools;
mod wire_models;

#[cfg(feature = "blocking")]
pub mod blocking;
#[cfg(feature = "blocking")]
mod blocking_operations;

pub use assistant::{
    Assistant, AssistantAnswer, AssistantEvent, AssistantOptions, AssistantStep, AssistantStream,
    AssistantStreamError, AssistantSupport,
};
pub use auth::{CredentialFuture, CredentialProvider};
pub use call::{CallFailure, CallMetadata, CallOptions, CallResult, RateLimit};
pub use capabilities::{Capabilities, ProbeReport, ProbeRequest};
pub use client::{Client, ClientBuilder};
pub use credentials::StoredLogin;
pub use error::{ApiError, Error, ErrorCategory, ErrorKind};
pub use knowledge_files::{
    FileIngestOptions, IngestContext, IngestWaitOptions, KnowledgeUploadOptions,
    KnowledgeUploadOutput,
};
pub use machine::MachineLogin;
pub use models::*;
pub use retry::{RetryPolicy, RetryTimeouts};
pub use routes::{Method, RouteRequest, RouteResponse};
pub use run::{
    RunCompletion, RunFinishError, RunFinishOptions, RunHandle, RunStartError, RunState,
};
pub use session_protection::{SessionProtectionState, SessionProtectionStore};
pub use token::TokenClaims;
pub use tools::{tool_definitions, AgentTools, ToolFormat, TOOL_NAMES};
pub use wire_models::*;
