use std::{
    collections::HashMap,
    env, fmt,
    future::Future,
    panic::{RefUnwindSafe, UnwindSafe},
    path::Path,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};

use reqwest::{
    header::{HeaderMap, HeaderValue, AUTHORIZATION},
    redirect::Policy,
    Client as HttpClient, RequestBuilder, StatusCode, Url,
};
use serde::{de::DeserializeOwned, Serialize};
use serde_json::{json, Value};

use crate::{
    capabilities::supports_namespace_hint,
    session_protection::{decode_answer, Unchecked},
    ApiError, CallFailure, CallMetadata, CallOptions, CallResult, Capabilities, DeleteResponse,
    Error, GetResponse, RetryPolicy, SearchRequest, SearchResponse, SetRequest, SetResponse,
    TokenClaims,
};
use tokio::sync::Mutex;
use unicode_general_category::{get_general_category, GeneralCategory};

const DEFAULT_URL: &str = "http://localhost:7777";
/// How long a capabilities snapshot answers `can_call` before it is fetched again.
const CAPS_MAX_AGE: Duration = Duration::from_secs(60);
/// The guide and the mentor's advice are fetched under a short timeout, so a
/// call at startup does not stall on them.
const ADVICE_TIMEOUT: Duration = Duration::from_secs(10);

fn advice_options() -> CallOptions {
    CallOptions::default().timeout(ADVICE_TIMEOUT)
}

async fn advice<T>(
    call: impl Future<Output = Result<CallResult<T>, CallFailure>>,
) -> Result<T, Error> {
    tokio::time::timeout(ADVICE_TIMEOUT, call)
        .await
        .map_err(|_| Error::Timeout)?
        .map(|result| result.data)
        .map_err(|failure| failure.error)
}

macro_rules! typed_call {
    ($method:ident, $with_options:ident, $request:ty, $response:ty, $op:literal) => {
        pub async fn $method(&self, request: $request) -> Result<$response, Error> {
            self.$with_options(request, CallOptions::default())
                .await
                .map(|result| result.data)
                .map_err(|failure| failure.error)
        }

        /// Call with per-request controls and final-attempt metadata.
        pub async fn $with_options(
            &self,
            request: $request,
            options: CallOptions,
        ) -> Result<CallResult<$response>, CallFailure> {
            self.call($op, &request, options).await
        }
    };
}

/// A client for ClickHouse Loom, bound to one identity.
///
/// Clones share a connection pool and may issue requests concurrently.
#[derive(Clone)]
pub struct Client {
    pub(crate) http: HttpClient,
    pub(crate) base_url: Url,
    pub(crate) auth: Arc<crate::auth::Auth>,
    pub(crate) timeout: Duration,
    identity: Value,
    consumer: String,
    retry: RetryPolicy,
    pub(crate) pacing: bool,
    pub(crate) ratelimit_max_wait: Duration,
    rate_state: Arc<Mutex<HashMap<String, Duration>>>,
    capabilities: Arc<Mutex<Option<(u64, Capabilities)>>>,
    pub(crate) run_context: Option<Arc<crate::run::RunContext>>,
    run_admission: Option<crate::run::RunPermit>,
    /// The latch over the application's store; every clone shares it.
    pub(crate) protection: Option<Arc<crate::session_protection::SessionProtection>>,
    declare_protection: bool,
    /// Calls of this client count as sent by the application on its own.
    automatic: bool,
}

/// Explicit endpoints and nonempty tokens override LOOM_BASE_URL and LOOM_API_KEY.
pub struct ClientBuilder {
    base_url: Option<String>,
    api_key: Option<String>,
    profile: Option<String>,
    provider: Option<Arc<dyn crate::CredentialProvider + UnwindSafe + RefUnwindSafe>>,
    identity: Value,
    consumer: String,
    timeout: Duration,
    retry: RetryPolicy,
    pacing: bool,
    ratelimit_max_wait: Duration,
    protection: Option<Arc<dyn crate::SessionProtectionStore + UnwindSafe + RefUnwindSafe>>,
    declare_protection: bool,
}

impl Client {
    pub(crate) fn run_permit(&self) -> Result<Option<crate::run::RunPermit>, CallFailure> {
        if let Some(permit) = &self.run_admission {
            return Ok(Some(permit.clone()));
        }
        self.run_context
            .as_ref()
            .map(|context| context.admit())
            .transpose()
    }

    // Internal continuations reuse admission without changing identity.
    pub(crate) fn admitted_client(&self) -> Result<Self, CallFailure> {
        Ok(self.with_run_permit(self.run_permit()?))
    }

    pub(crate) fn with_run_permit(&self, permit: Option<crate::run::RunPermit>) -> Self {
        Self {
            run_admission: permit,
            ..self.clone()
        }
    }

    pub(crate) fn lifecycle_client(&self, begin: &crate::RunBeginInput) -> Self {
        let mut client = self.clone();
        client.run_context = None;
        client.run_admission = None;
        client
            .identity
            .as_object_mut()
            .expect("client identity")
            .remove("run_id");
        for (key, value) in [("org", &begin.org), ("namespace", &begin.namespace)] {
            if client.identity.get(key).and_then(Value::as_str) == Some("") {
                if let Some(value) = value {
                    client.identity[key] = json!(value);
                }
            }
        }
        for (key, value) in [
            ("user_id", &begin.user_id),
            ("session_id", &begin.session_id),
        ] {
            if let Some(value) = value {
                client.identity[key] = json!(value);
            }
        }
        client
    }

    pub(crate) fn bind_run(&self, context: Arc<crate::run::RunContext>) -> Self {
        Self {
            run_context: Some(context),
            run_admission: None,
            ..self.clone()
        }
    }

    pub(crate) fn effective_identity(&self) -> &Value {
        &self.identity
    }

    pub(crate) fn file_scope(&self) -> Result<(String, String), Error> {
        let scope = |key: &str| {
            self.identity
                .get(key)
                .and_then(Value::as_str)
                .filter(|value| !value.is_empty())
                .map(str::to_owned)
                .ok_or_else(|| Error::Input(format!("file operations require an explicit {key}")))
        };
        Ok((scope("org")?, scope("namespace")?))
    }
    typed_call!(
        health,
        health_with_options,
        crate::OpsHealthInput,
        crate::OpsHealthOutput,
        "ops.health"
    );
    typed_call!(
        capabilities,
        capabilities_with_options,
        crate::OpsCapabilitiesInput,
        crate::OpsCapabilitiesOutput,
        "ops.capabilities"
    );

    pub fn builder(
        org: impl Into<String>,
        namespace: impl Into<String>,
        agent: impl Into<String>,
    ) -> ClientBuilder {
        ClientBuilder {
            base_url: None,
            api_key: None,
            profile: None,
            provider: None,
            identity: json!({"org": org.into(), "namespace": namespace.into(), "agent": agent.into()}),
            consumer: String::new(),
            timeout: Duration::from_secs(60),
            retry: RetryPolicy::default(),
            pacing: true,
            ratelimit_max_wait: Duration::from_secs(15),
            protection: None,
            declare_protection: false,
        }
    }

    /// Fetch capabilities and report missing operations and request fields.
    ///
    /// Each probe fetches a fresh report. Only call failures return an error.
    pub async fn probe(&self, request: crate::ProbeRequest) -> Result<crate::ProbeReport, Error> {
        self.probe_with_options(request, CallOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// Probe with per-request controls and final-attempt metadata.
    pub async fn probe_with_options(
        &self,
        request: crate::ProbeRequest,
        options: CallOptions,
    ) -> Result<CallResult<crate::ProbeReport>, CallFailure> {
        let result = self
            .capabilities_with_options(crate::OpsCapabilitiesInput::new(), options)
            .await?;
        Ok(CallResult {
            data: crate::capabilities::compare(request, result.data),
            metadata: result.metadata,
        })
    }

    /// The most recently acquired token's payload, decoded and not verified.
    /// A dynamic source has no claims before its first successful acquisition.
    ///
    /// The server verifies every call. The SDK uses the claims for role hints.
    pub fn token_claims(&self) -> Option<TokenClaims> {
        self.auth.snapshot().1
    }

    /// The deployment's served operations with this token's claims.
    ///
    /// A snapshot at most `max_age` old is reused; a zero age fetches again. A
    /// failed fetch is an error and is not cached.
    pub async fn permissions(&self, max_age: Duration) -> Result<Capabilities, Error> {
        let client = self.admitted_client().map_err(|failure| failure.error)?;
        let token = client.auth.token().await?;
        client.permissions_with_token(max_age, token).await
    }

    async fn permissions_with_token(
        &self,
        max_age: Duration,
        token: String,
    ) -> Result<Capabilities, Error> {
        let mut cache = self.capabilities.lock().await;
        let generation = self.auth.generation_for(&token);
        if let Some((_, caps)) = cache.as_ref().filter(|(version, caps)| {
            Some(*version) == generation && !max_age.is_zero() && caps.age() <= max_age
        }) {
            return Ok(caps.clone());
        }
        let (output, token) = self
            .call_with_token(
                "ops.capabilities",
                &crate::OpsCapabilitiesInput::new(),
                CallOptions::default(),
                Some(token),
            )
            .await
            .map_err(|failure| failure.error)?;
        let caps = Capabilities::new(output.data, crate::token::decode_token_claims(Some(&token)));
        // A concurrent request can replace credentials while this fetch is pending.
        if let Some(generation) = self.auth.generation_for(&token) {
            *cache = Some((generation, caps.clone()));
        }
        Ok(caps)
    }

    /// Compare the token's claimed role and write scope with the requirement
    /// for `op` on this client's explicit org and namespace. `None` means the
    /// comparison is unavailable. The server checks live grants and policies.
    pub async fn can_call(&self, op: &str) -> Result<Option<bool>, Error> {
        let client = self.admitted_client().map_err(|failure| failure.error)?;
        let org = self.identity["org"].as_str().unwrap_or_default().trim();
        let namespace = self.identity["namespace"]
            .as_str()
            .unwrap_or_default()
            .trim();
        let token = client.auth.token().await?;
        let claims = crate::token::decode_token_claims(Some(&token));
        if claims.as_ref().and_then(|c| c.org.as_deref()) != Some(org)
            || crate::token::role_on(claims.as_ref(), Some(namespace)).is_none()
            || !supports_namespace_hint(op)
        {
            return Ok(None);
        }
        let caps = client.permissions_with_token(CAPS_MAX_AGE, token).await?;
        let Some(token_org) = caps
            .claims
            .as_ref()
            .and_then(|claims| claims.org.as_deref())
        else {
            return Ok(None);
        };
        // A blank org uses server resolution; a plane default can differ from
        // the token's org. Explicit target operations are not this bound scope.
        if org != token_org
            || crate::token::role_on(caps.claims.as_ref(), Some(namespace)).is_none()
        {
            return Ok(None);
        }
        Ok(caps.can_call(op, Some(namespace)))
    }

    /// How to use Loom, as Markdown: `Skill` is the loop, where each kind of
    /// state goes and how to read answers; `Reference` is every plane with its
    /// operations; `All` is both. Put it in the system prompt of an agent that
    /// has no plugin to carry it.
    pub async fn guide(&self, part: crate::MentorGuideInputPart) -> Result<String, Error> {
        let guide = advice(self.mentor_guide_with_options(
            crate::MentorGuideInput::new().part(part),
            advice_options(),
        ))
        .await?;
        Ok(guide.text)
    }

    /// Request `mentor.brief` for this agent using the server's default lookback.
    /// The response's `window_seconds` reports the window the server used.
    pub async fn mentor(&self) -> Result<crate::MentorBriefOutput, Error> {
        self.brief(None).await
    }

    /// [`Client::mentor`] with a requested lookback of `window_seconds`.
    /// Read the response's `window_seconds` for the window the server used.
    pub async fn mentor_with_window(
        &self,
        window_seconds: i64,
    ) -> Result<crate::MentorBriefOutput, Error> {
        self.brief(Some(window_seconds)).await
    }

    async fn brief(&self, window_seconds: Option<i64>) -> Result<crate::MentorBriefOutput, Error> {
        let agent = self.identity["agent"].as_str().unwrap_or_default();
        let request = crate::MentorBriefInput::new().agent(agent);
        let request = match window_seconds {
            Some(seconds) => request.window_seconds(seconds),
            None => request,
        };
        advice(self.mentor_brief_with_options(request, advice_options())).await
    }

    pub async fn set(&self, request: SetRequest) -> Result<SetResponse, Error> {
        self.set_with_options(request, CallOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// Save memory with per-call options and response or failure metadata.
    pub async fn set_with_options(
        &self,
        request: SetRequest,
        options: CallOptions,
    ) -> Result<CallResult<SetResponse>, CallFailure> {
        self.call("memory.set", &request, options).await
    }

    pub async fn get(&self, memory_key: &str) -> Result<GetResponse, Error> {
        self.get_with_options(memory_key, CallOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// Read memory with per-call options and response or failure metadata.
    pub async fn get_with_options(
        &self,
        memory_key: &str,
        options: CallOptions,
    ) -> Result<CallResult<GetResponse>, CallFailure> {
        self.call(
            "memory.get",
            &crate::MemoryGetInput::new(memory_key),
            options,
        )
        .await
    }

    pub async fn search(&self, request: SearchRequest) -> Result<SearchResponse, Error> {
        self.search_with_options(request, CallOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// Search memory with per-call options and response or failure metadata.
    pub async fn search_with_options(
        &self,
        request: SearchRequest,
        options: CallOptions,
    ) -> Result<CallResult<SearchResponse>, CallFailure> {
        self.call("memory.search", &request, options).await
    }

    pub async fn delete(&self, memory_key: &str) -> Result<DeleteResponse, Error> {
        self.delete_with_options(memory_key, CallOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// Delete memory with per-call options and response or failure metadata.
    pub async fn delete_with_options(
        &self,
        memory_key: &str,
        options: CallOptions,
    ) -> Result<CallResult<DeleteResponse>, CallFailure> {
        self.call(
            "memory.delete",
            &crate::MemoryDeleteInput::new(memory_key),
            options,
        )
        .await
    }

    /// Return a client with another policy, sharing the pool and rate-limit state.
    /// Use this clone for calls needing an override; the original is unchanged.
    pub fn with_retry(&self, retry: RetryPolicy) -> Result<Self, Error> {
        retry.validate()?;
        Ok(Self {
            retry,
            ..self.clone()
        })
    }

    /// Return a client whose calls count as sent by the application on its own (a
    /// hook, a callback, a background flush), not chosen by an agent. It shares the
    /// pool, the rate-limit state and the session protection store.
    ///
    /// Before each attempt of a session-content operation, of an operation this crate
    /// does not know and of every route request, the returned client reads the store
    /// and refuses to send with [`Error::AutomaticCaptureSuppressed`] once the store
    /// reads anything but clean. On a client built without a store each such call is
    /// refused with [`Error::SessionProtectionUnavailable`].
    pub fn with_automatic_capture(&self) -> Self {
        Self {
            automatic: true,
            ..self.clone()
        }
    }

    /// Refuse a send the application makes on its own once the store does not read
    /// clean. A client not marked by `with_automatic_capture` is never refused.
    pub(crate) async fn automatic_allowed(&self, session_content: bool) -> Result<(), Error> {
        if !self.automatic || !session_content {
            return Ok(());
        }
        let Some(protection) = &self.protection else {
            return Err(Error::SessionProtectionUnavailable);
        };
        if protection.protected().await {
            return Err(Error::AutomaticCaptureSuppressed);
        }
        Ok(())
    }

    /// Check an answer's body before any of it reaches the caller.
    pub(crate) async fn observed(&self, status: u16, body: &[u8]) -> Result<(), Error> {
        match &self.protection {
            Some(protection) => protection.observe(status, body).await,
            None => Ok(()),
        }
    }

    /// The error for an answer whose headers arrived and whose body did not, or was
    /// dropped unread: with a store the conversation is protected and the answer
    /// withheld.
    pub(crate) async fn unobserved(&self) -> Option<Error> {
        match &self.protection {
            Some(protection) => Some(protection.refuse().await),
            None => None,
        }
    }

    /// Call any dotted wire operation, decoding its response as `T`.
    ///
    /// Known operations use generated identity and retry policies. Unknown operations
    /// receive the client's org and namespace and are treated as non-idempotent.
    /// They can retry connection failures and responses that show the handler did
    /// not run (HTTP 408 or `AUTH_UNAVAILABLE`), subject to the retry policy.
    /// HTTP 429 uses the client's separate pacing budget.
    pub async fn call<T: DeserializeOwned>(
        &self,
        op: &str,
        request: &impl Serialize,
        options: CallOptions,
    ) -> Result<CallResult<T>, CallFailure> {
        self.call_with_token(op, request, options, None)
            .await
            .map(|(result, _)| result)
    }

    async fn call_with_token<T: DeserializeOwned>(
        &self,
        op: &str,
        request: &impl Serialize,
        options: CallOptions,
        token: Option<String>,
    ) -> Result<(CallResult<T>, String), CallFailure> {
        self.call_observed(op, request, options, token, None).await
    }

    pub(crate) async fn call_with_submission<T: DeserializeOwned>(
        &self,
        op: &str,
        request: &impl Serialize,
        options: CallOptions,
        submission: Arc<AtomicBool>,
    ) -> Result<CallResult<T>, CallFailure> {
        self.call_observed(op, request, options, None, Some(submission))
            .await
            .map(|(result, _)| result)
    }

    async fn call_observed<T: DeserializeOwned>(
        &self,
        op: &str,
        request: &impl Serialize,
        options: CallOptions,
        token: Option<String>,
        submission: Option<Arc<AtomicBool>>,
    ) -> Result<(CallResult<T>, String), CallFailure> {
        let _permit = self.run_permit()?;
        if !valid_operation(op) {
            return Err(Error::Input("operation must be a dotted identifier".into()).into());
        }
        let policy = crate::wire_models::OP_POLICIES
            .iter()
            .find(|(name, _, _, _, _)| *name == op);
        let idempotent = policy.is_some_and(|(_, idempotent, _, _, _)| *idempotent);
        let read_only = policy.is_some_and(|(_, _, read_only, _, _)| *read_only);
        let resendable = idempotent && !read_only;
        // The server keeps the answer of a keyed call: not for a read-only operation, nor
        // for one that declares `replays` false, whose resend runs it again.
        let server_replays = !read_only && !crate::wire_models::NO_REPLAY_OPS.contains(&op);
        // An operation the generated table lacks counts as session content.
        let session_content =
            policy.is_none() || crate::wire_models::SESSION_CONTENT_OPS.contains(&op);
        options.validate(resendable)?;
        let retry = options.retry.as_ref().unwrap_or(&self.retry);
        let mut body = serde_json::to_value(request)
            .map_err(|e| Error::Input(format!("cannot encode request: {e}")))?;
        let fields = body
            .as_object_mut()
            .ok_or_else(|| Error::Input("request must be an object".into()))?;
        if op == "memory.set" && fields.get("value").is_some_and(Value::is_null) {
            return Err(Error::Input("memory.set value cannot be null".into()).into());
        }
        if op == "collection.delete"
            && fields
                .get("namespace")
                .and_then(Value::as_str)
                .is_none_or(|target| target.trim().is_empty())
        {
            return Err(
                Error::Input("collection.delete requires a target namespace".into()).into(),
            );
        }
        if op == "memory.search" {
            // Search identity fields are filters; write authorship must not narrow recall.
            fields.entry("agent").or_insert_with(|| json!("*"));
        }
        // Only declared identity fields are stamped; optional reader filters survive.
        let identity_fields = policy.map_or(&["org", "namespace"][..], |(_, _, _, keys, _)| *keys);
        for &key in identity_fields {
            if key == "run_id" && self.run_context.is_some() {
                continue;
            }
            if let Some(value) = self.identity.get(key) {
                if matches!(key, "org" | "namespace") && value == "" {
                    if key == "org" {
                        fields.entry(key).or_insert_with(|| value.clone());
                    }
                } else {
                    fields.insert(key.into(), value.clone());
                }
            }
        }
        if let Some((_, _, _, _, defaults)) = policy {
            for key in *defaults {
                if *key == "run_id" && self.run_context.is_some() {
                    continue;
                }
                if let Some(value) = self.identity.get(*key) {
                    if *key == "namespace" && value == "" {
                        continue;
                    }
                    fields.entry(*key).or_insert_with(|| value.clone());
                }
            }
        }
        if let Some(context) = &self.run_context {
            if !matches!(
                op,
                "memory.search" | "memory.search_trace" | "memory.ask" | "memory.list"
            ) && policy.is_some_and(|(_, _, _, identity, defaults)| {
                identity.contains(&"run_id") || defaults.contains(&"run_id")
            }) {
                fields
                    .entry("run_id")
                    .or_insert_with(|| json!(context.id()));
            }
        }
        // Missing namespaces get tokenless defaults or required-field validation.
        // A blank string can instead reach a write handler as a real target.
        if fields
            .get("namespace")
            .and_then(Value::as_str)
            .is_some_and(|namespace| namespace.trim().is_empty())
        {
            fields.remove("namespace");
        }
        // A body that names its own consumer wins.
        if !self.consumer.is_empty()
            && fields
                .get("consumer")
                .is_none_or(|value| consumer_value(value).is_empty())
        {
            fields.insert("consumer".into(), json!(self.consumer));
        }
        let url = self
            .base_url
            .join(&format!("v1/{op}"))
            .map_err(|_| Error::Configuration("cannot construct operation URL".into()))?;
        let idempotency_key = options
            .idempotency_key
            .or_else(|| resendable.then(request_id));
        let request_id = options.request_id.unwrap_or_else(request_id);
        if self.pacing {
            let delay = self
                .rate_state
                .lock()
                .await
                .get(op)
                .copied()
                .unwrap_or_default();
            if !delay.is_zero() {
                log::warn!(target: "clickhouse_loom", "{op} pacing wait_ms={} rid={request_id}", delay.as_millis());
                tokio::time::sleep(delay).await;
            }
        }
        let started = Instant::now();
        let mut sent = 0_u64;
        let mut attempt = 0_u32;
        let mut slept = Duration::ZERO;
        let mut paced = Duration::ZERO;
        let mut refreshed = false;
        let mut token = match token {
            Some(token) => token,
            None => self.auth.token().await?,
        };
        let mut ambiguity = None;
        let mut last_metadata = None;
        loop {
            // Checked before every dispatch: a mark between attempts stops the resend,
            // and the refusal carries the metadata of the attempt that was sent.
            if let Err(error) = self.automatic_allowed(session_content).await {
                return Err(CallFailure {
                    error,
                    metadata: last_metadata.take(),
                });
            }
            attempt += 1;
            let mut request = self
                .identified(
                    self.http.post(url.clone()).json(&body),
                    &request_id,
                    options.timeout,
                    &token,
                )
                .header("x-loom-retry-count", sent.to_string());
            if let Some(key) = &idempotency_key {
                request = request.header("idempotency-key", key);
            }
            if self.run_context.is_none() {
                if let Some(run_id) = self.identity.get("run_id").and_then(Value::as_str) {
                    request = request.header("x-loom-run-id", run_id);
                }
            }
            sent += 1;
            let mut metadata = CallMetadata::new(&request_id, sent);
            log::debug!(target: "clickhouse_loom", "{op} attempt={attempt} sent={sent} rid={request_id}");
            let previously_submitted = submission
                .as_ref()
                .is_some_and(|submission| submission.load(Ordering::Acquire));
            let received = async {
                if let Some(submission) = &submission {
                    submission.store(true, Ordering::Release);
                }
                let (status, headers, response) = send(request, &mut metadata).await?;
                // From the head until the body is in hand, a dropped call marks the store.
                let mut unchecked = Unchecked::armed(self.protection.as_ref());
                if status == StatusCode::UNAUTHORIZED {
                    self.auth.reject(&token);
                }
                // Completion admission refusals are known before reading the body.
                if matches!(status.as_u16(), 401 | 408 | 429) {
                    if let Some(submission) = &submission {
                        submission.store(previously_submitted, Ordering::Release);
                    }
                }
                let bytes = response.bytes().await;
                unchecked.disarm();
                Ok::<_, reqwest::Error>((status, headers, bytes?))
            }
            .await;
            let (error, allowed, hint) = match received {
                Err(error) => {
                    // The headers arrived and the body did not: nothing can be checked.
                    if let Some(status) = metadata.status {
                        if let Some(error) = self.unobserved().await {
                            log::error!(target: "clickhouse_loom", "{op} session_protection status={status} attempts={sent} rid={request_id}");
                            return Err(CallFailure {
                                error,
                                metadata: Some(Box::new(metadata)),
                            });
                        }
                    }
                    if error.is_connect() {
                        if let Some(submission) = &submission {
                            submission.store(previously_submitted, Ordering::Release);
                        }
                    }
                    let allowed = retry.retries_transport(&error, resendable)
                        && (error.is_connect() || idempotent);
                    (Error::Transport(error.without_url()), allowed, None)
                }
                Ok((status, headers, bytes)) => {
                    // Before the body is read as an error, retried or decoded.
                    if let Err(error) = self.observed(status.as_u16(), &bytes).await {
                        log::error!(target: "clickhouse_loom", "{op} session_protection status={} attempts={sent} rid={request_id}", status.as_u16());
                        return Err(CallFailure {
                            error,
                            metadata: Some(Box::new(metadata)),
                        });
                    }
                    let api_error = (!status.is_success())
                        .then(|| ApiError::from_response(status.as_u16(), &headers, &bytes));
                    if api_error.as_ref().is_some_and(|error| {
                        error.handler_never_ran()
                            || (op == "run.complete"
                                && matches!(
                                    (error.status, error.code.as_str()),
                                    (400, "IDENTITY_INCOMPLETE")
                                        | (403, "AUTH_INSUFFICIENT" | "POLICY_FORBIDDEN")
                                ))
                    }) {
                        if let Some(submission) = &submission {
                            submission.store(previously_submitted, Ordering::Release);
                        }
                    }
                    self.record_rate_state(op, &headers).await;
                    if status == StatusCode::UNAUTHORIZED && !refreshed {
                        refreshed = true;
                        match self.auth.refresh(&token).await {
                            Ok(Some(replacement)) => {
                                // Server replay keys include the authenticated principal.
                                if !crate::token::same_principal(&token, &replacement) {
                                    if let Some(error) = ambiguity.take() {
                                        return Err(CallFailure {
                                            error,
                                            metadata: Some(Box::new(metadata)),
                                        });
                                    }
                                }
                                token = replacement;
                                last_metadata = Some(Box::new(metadata));
                                continue;
                            }
                            Ok(None) => {}
                            Err(error) => {
                                return Err(CallFailure {
                                    error,
                                    metadata: Some(Box::new(metadata)),
                                })
                            }
                        }
                    }
                    if status.is_success() {
                        if let Some(error) = past_time_not_answered(op, &body, &bytes) {
                            log::error!(target: "clickhouse_loom", "{op} past_time_not_answered attempts={sent} rid={request_id}");
                            return Err(CallFailure {
                                error,
                                metadata: Some(Box::new(metadata)),
                            });
                        }
                        // The client sends no audience header.
                        if let Some(error) =
                            crate::not_applied::not_applied(op, &body, &bytes, false)
                        {
                            // The failure keeps the answer's notes, `ignored_args` among them.
                            metadata.record_notes(&bytes);
                            log::error!(target: "clickhouse_loom", "{op} not_applied attempts={sent} rid={request_id}");
                            return Err(CallFailure {
                                error,
                                metadata: Some(Box::new(metadata)),
                            });
                        }
                        let result = decode_answer(&bytes).map_err(|source| Error::Protocol {
                            status: status.as_u16(),
                            source,
                        });
                        if result.is_ok() {
                            log::info!(target: "clickhouse_loom", "{op} status={} elapsed_ms={} attempts={sent} rid={request_id}", status.as_u16(), started.elapsed().as_millis());
                        } else {
                            log::error!(target: "clickhouse_loom", "{op} invalid_response status={} attempts={sent} rid={request_id}", status.as_u16());
                        }
                        return match result {
                            Ok(data) => {
                                metadata.record_notes(&bytes);
                                Ok((CallResult { data, metadata }, token))
                            }
                            Err(error) => Err(CallFailure {
                                error,
                                metadata: Some(Box::new(metadata)),
                            }),
                        };
                    }
                    let mut error = api_error.expect("non-success response");
                    error.request_id.get_or_insert_with(|| request_id.clone());
                    // The server answers a 429 before running any operation.
                    if status.as_u16() == 429 && self.pacing {
                        let delay = pacing_delay(
                            error.retry_after_s,
                            self.ratelimit_max_wait.saturating_sub(paced),
                        );
                        if !delay.is_zero() {
                            log::warn!(target: "clickhouse_loom", "{op} status=429 wait_ms={} attempts={sent} rid={request_id}", delay.as_millis());
                            tokio::time::sleep(delay).await;
                            paced += delay;
                            attempt = 0;
                            slept = Duration::ZERO;
                            last_metadata = Some(Box::new(metadata));
                            continue;
                        }
                    }
                    // A status retry runs the operation again. Only a declared
                    // idempotent one is safe, unless the answer proves nothing ran.
                    let allowed = (idempotent || error.handler_never_ran())
                        && status.as_u16() != 429
                        && retry.statuses.contains(&status.as_u16())
                        && !error.forbids_retry();
                    let hint = error.retry_after_s;
                    (Error::Api(Box::new(error)), allowed, hint)
                }
            };
            let delay = retry.delay(attempt, hint);
            let status = match &error {
                Error::Api(api) => api.status,
                _ => 0,
            };
            if !allowed
                || attempt >= retry.max_attempts
                || retry
                    .total_backoff_budget
                    .is_some_and(|budget| delay > budget.saturating_sub(slept))
            {
                log::error!(target: "clickhouse_loom", "{op} failed status={status} elapsed_ms={} attempts={sent} rid={request_id}", started.elapsed().as_millis());
                let mut error = error;
                if let Error::Api(api) = &mut error {
                    api.mark_maybe_applied(idempotent);
                }
                return Err(CallFailure {
                    error,
                    metadata: Some(Box::new(metadata)),
                });
            }
            log::warn!(target: "clickhouse_loom", "{op} retry status={status} attempt={attempt} wait_ms={} rid={request_id}", delay.as_millis());
            // A resend under another principal misses the server's replay of this attempt
            // (the `same_principal` check on the next 401); an operation that keeps no replay
            // runs again anyway.
            if server_replays
                && match &error {
                    Error::Transport(transport) => !transport.is_connect(),
                    Error::Api(api) => !api.handler_never_ran(),
                    _ => false,
                }
            {
                ambiguity = Some(error);
            }
            tokio::time::sleep(delay).await;
            slept = slept.saturating_add(delay);
            last_metadata = Some(Box::new(metadata));
        }
    }

    async fn record_rate_state(&self, op: &str, headers: &HeaderMap) {
        if let Some(rate) = crate::call::rate_limit(headers) {
            let delay = if rate.remaining < 1 {
                Duration::from_secs_f64(
                    (rate.reset_s as f64 / rate.limit.max(1) as f64).clamp(0.0, 5.0),
                )
            } else {
                Duration::ZERO
            };
            self.rate_state.lock().await.insert(op.to_owned(), delay);
        }
    }

    /// One request to this server with the SDK identity headers, `X-Request-Id`,
    /// the credential and a per-call timeout.
    pub(crate) fn identified(
        &self,
        request: RequestBuilder,
        request_id: &str,
        timeout: Option<Duration>,
        token: &str,
    ) -> RequestBuilder {
        self.identified_untimed(request, request_id, token)
            .timeout(timeout.unwrap_or(self.timeout))
    }

    pub(crate) fn namespace(&self) -> &str {
        self.identity
            .get("namespace")
            .and_then(Value::as_str)
            .unwrap_or("")
    }

    pub(crate) fn identified_untimed(
        &self,
        request: RequestBuilder,
        request_id: &str,
        token: &str,
    ) -> RequestBuilder {
        let request = request
            .header("x-request-id", request_id)
            .header(
                "user-agent",
                concat!("loom-rust/", env!("CARGO_PKG_VERSION")),
            )
            .header(
                "x-loom-sdk",
                concat!("loom-rust/", env!("CARGO_PKG_VERSION")),
            )
            .header(
                "x-loom-runtime",
                format!("rust {} {}", env::consts::OS, env::consts::ARCH),
            );
        let request = if let Some(context) = &self.run_context {
            request.header("x-loom-run-id", context.id())
        } else {
            request
        };
        let request = if self.declare_protection {
            request.header("x-loom-session-protection", "v1")
        } else {
            request
        };
        match crate::auth::Auth::header(token).expect("credential was validated") {
            Some(authorization) => request.header(AUTHORIZATION, authorization),
            None => request,
        }
    }
}

/// Send one request and record its status and headers, which the metadata
/// keeps when the body then fails to arrive.
pub(crate) async fn send(
    request: RequestBuilder,
    metadata: &mut CallMetadata,
) -> Result<(StatusCode, HeaderMap, reqwest::Response), reqwest::Error> {
    let response = request.send().await?;
    let status = response.status();
    let headers = response.headers().clone();
    metadata.record_response(status.as_u16(), &headers);
    Ok((status, headers, response))
}

impl ClientBuilder {
    /// Use a stored login profile and its server.
    pub fn profile(mut self, profile: impl Into<String>) -> Self {
        self.profile = Some(profile.into());
        self
    }

    /// Use an application credential source instead of local credential discovery.
    ///
    /// The provider must be unwind-safe so the builder can cross a `catch_unwind` boundary.
    /// These bounds apply to the provider, not to the futures it returns.
    ///
    /// Providers with state that is not unwind-safe cannot be passed to the builder:
    ///
    /// ```compile_fail
    /// use clickhouse_loom::{Client, CredentialFuture, CredentialProvider};
    ///
    /// struct Provider(tokio::sync::Mutex<String>);
    ///
    /// impl CredentialProvider for Provider {
    ///     fn token(&self) -> CredentialFuture<'_> {
    ///         Box::pin(async { Ok(self.0.lock().await.clone()) })
    ///     }
    /// }
    ///
    /// let provider = Provider(tokio::sync::Mutex::new("token".into()));
    /// let builder = Client::builder("org", "namespace", "agent").credential_provider(provider);
    /// ```
    pub fn credential_provider(
        mut self,
        provider: impl crate::CredentialProvider + UnwindSafe + RefUnwindSafe,
    ) -> Self {
        self.provider = Some(Arc::new(provider));
        self
    }

    /// Hold the session protection state of this client's conversation in an
    /// application store.
    ///
    /// With a store the client checks every answer for the server's `mirrored` mark
    /// before returning it, marks the store for a flagged answer, withholds an answer
    /// it cannot check, and refuses the calls of [`Client::with_automatic_capture`]
    /// once the store reads protected. A store alone sends no declaration; see
    /// [`ClientBuilder::declare_session_protection`].
    ///
    /// The store must be unwind-safe so the builder can cross a `catch_unwind` boundary.
    pub fn session_protection(
        mut self,
        store: impl crate::SessionProtectionStore + UnwindSafe + RefUnwindSafe,
    ) -> Self {
        self.protection = Some(Arc::new(store));
        self
    }

    /// Send `X-Loom-Session-Protection: v1` on every request (default: false).
    ///
    /// The declaration is a promise that text of a private source reaches nothing
    /// the application sends later on its own. It needs a
    /// [`ClientBuilder::session_protection`] store: without one `build` fails.
    pub fn declare_session_protection(mut self, declare: bool) -> Self {
        self.declare_protection = declare;
        self
    }

    pub fn base_url(mut self, base_url: impl Into<String>) -> Self {
        self.base_url = Some(base_url.into());
        self
    }

    /// A nonempty token overrides discovery; an empty token uses environment or local credentials.
    pub fn api_key(mut self, api_key: impl Into<String>) -> Self {
        self.api_key = Some(api_key.into());
        self
    }

    pub fn user_id(mut self, user_id: impl Into<String>) -> Self {
        self.identity["user_id"] = json!(user_id.into());
        self
    }

    pub fn session_id(mut self, session_id: impl Into<String>) -> Self {
        self.identity["session_id"] = json!(session_id.into());
        self
    }

    pub fn run_id(mut self, run_id: impl Into<String>) -> Self {
        self.identity["run_id"] = json!(run_id.into());
        self
    }

    /// The product this process speaks for: stamped on every operation body
    /// that names none and stored on the ledgers. An empty label stamps nothing.
    pub fn consumer(mut self, consumer: impl Into<String>) -> Self {
        self.consumer = consumer_label(&consumer.into());
        self
    }

    pub fn timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }

    pub fn retry(mut self, retry: RetryPolicy) -> Self {
        self.retry = retry;
        self
    }

    /// Wait on 429 responses and recorded rate-limit headers (default: true).
    pub fn pacing(mut self, pacing: bool) -> Self {
        self.pacing = pacing;
        self
    }

    /// Total 429 sleep budget per call (default: 15 seconds).
    pub fn ratelimit_max_wait(mut self, wait: Duration) -> Self {
        self.ratelimit_max_wait = wait;
        self
    }

    pub fn build(self) -> Result<Client, Error> {
        if self.declare_protection && self.protection.is_none() {
            return Err(Error::Configuration(
                "declare_session_protection needs a session_protection store".into(),
            ));
        }
        let api_key = self.api_key.filter(|key| !key.trim().is_empty());
        if (api_key.is_some() && (self.profile.is_some() || self.provider.is_some()))
            || (self.profile.is_some() && self.provider.is_some())
        {
            return Err(Error::Configuration(
                "configure only one credential source".into(),
            ));
        }
        // A profile that cannot be read advises a sign-in at the address the builder was given.
        let login = match self.profile {
            Some(profile) => Some(crate::StoredLogin::load(
                crate::credentials::default_path()?,
                profile,
                self.base_url.as_deref(),
            )?),
            None => None,
        };
        let bound_server = login
            .as_ref()
            .map(|login| login.server())
            .or_else(|| self.provider.as_ref().and_then(|p| p.server()));
        if let (Some(base), Some(server)) = (&self.base_url, bound_server) {
            if !crate::credentials::same_server(base, server) {
                return Err(Error::Configuration(
                    "login profile belongs to another server".into(),
                ));
            }
        }
        self.retry.validate()?;
        if self.timeout.is_zero() {
            return Err(Error::Configuration("timeout must be positive".into()));
        }
        let mut identity = self.identity;
        for key in ["org", "namespace"] {
            if identity[key].as_str().unwrap_or("").trim().is_empty() {
                identity[key] = json!("");
            }
        }
        if identity["agent"].as_str().unwrap_or("").trim().is_empty() {
            let agent = default_agent_name();
            log::warn!(target: "clickhouse_loom", "agent name is blank; using {agent:?}");
            identity["agent"] = json!(agent);
        }
        if let Some(run_id) = identity.get("run_id").and_then(Value::as_str) {
            HeaderValue::from_str(run_id)
                .map_err(|_| Error::Configuration("invalid run ID header".into()))?;
        }
        let endpoint = self
            .base_url
            .or_else(|| bound_server.map(str::to_owned))
            .or_else(|| env_value("LOOM_BASE_URL"))
            .unwrap_or_else(|| DEFAULT_URL.into());
        let mut base_url =
            Url::parse(&endpoint).map_err(|_| Error::Configuration("invalid base URL".into()))?;
        if !matches!(base_url.scheme(), "http" | "https")
            || base_url.host_str().is_none()
            || !base_url.username().is_empty()
            || base_url.password().is_some()
            || base_url.query().is_some()
            || base_url.fragment().is_some()
        {
            return Err(Error::Configuration(
                "base URL must be HTTP(S) with no credentials, query or fragment".into(),
            ));
        }
        if !base_url.path().ends_with('/') {
            let path = format!("{}/", base_url.path());
            base_url.set_path(&path);
        }
        let mut provider = self
            .provider
            .map(|provider| provider as Arc<dyn crate::CredentialProvider>)
            .or_else(|| login.map(|login| Arc::new(login) as Arc<dyn crate::CredentialProvider>));
        let mut token = api_key.or_else(|| {
            if provider.is_none() {
                env_value("LOOM_API_KEY")
            } else {
                None
            }
        });
        if token.is_none() && provider.is_none() {
            provider = crate::MachineLogin::from_env(&endpoint)?
                .map(|login| Arc::new(login) as Arc<dyn crate::CredentialProvider>);
        }
        if token.is_none() && provider.is_none() {
            provider = crate::StoredLogin::discover(&endpoint)?
                .map(|login| Arc::new(login) as Arc<dyn crate::CredentialProvider>);
            if provider.is_none() {
                token = crate::credentials::default_path()
                    .ok()
                    .and_then(|path| std::fs::read_to_string(path.with_file_name("token")).ok())
                    .map(|text| text.trim().lines().next().unwrap_or("").trim().to_owned());
            }
        }
        let auth = crate::auth::Auth::new(token.unwrap_or_default(), provider)?;
        let http = HttpClient::builder()
            .redirect(Policy::none())
            .retry(reqwest::retry::never())
            .build()
            .map_err(|e| Error::Transport(e.without_url()))?;
        Ok(Client {
            http,
            base_url,
            auth,
            timeout: self.timeout,
            identity,
            consumer: self.consumer,
            retry: self.retry,
            pacing: self.pacing,
            ratelimit_max_wait: self.ratelimit_max_wait,
            rate_state: Arc::new(Mutex::new(HashMap::new())),
            capabilities: Arc::new(Mutex::new(None)),
            run_context: None,
            run_admission: None,
            protection: self.protection.map(|store| {
                Arc::new(crate::session_protection::SessionProtection::new(
                    store as Arc<dyn crate::SessionProtectionStore>,
                ))
            }),
            declare_protection: self.declare_protection,
            automatic: false,
        })
    }
}

/// A real name for an anonymous agent: the program under an `sdk-rust:`
/// prefix, so profiles, costs and provenance are per bot.
fn default_agent_name() -> String {
    let program = env::args_os()
        .next()
        .and_then(|arg| {
            Path::new(&arg)
                .file_name()
                .map(|name| name.to_string_lossy().into_owned())
        })
        .unwrap_or_default();
    agent_name_for(&program, env::consts::EXE_EXTENSION)
}

fn agent_name_for(program: &str, executable_extension: &str) -> String {
    let program = if executable_extension.is_empty() {
        program
    } else {
        program
            .rsplit_once('.')
            .filter(|(_, suffix)| suffix.eq_ignore_ascii_case(executable_extension))
            .map_or(program, |(stem, _)| stem)
    };
    format!(
        "sdk-rust:{}",
        if program.is_empty() { "bot" } else { program }
    )
}

/// The server bounds the ledger's `consumer` column to this many characters.
const CONSUMER_MAX_CHARS: usize = 64;

/// The ASCII space, or a character of no control, format, separator, private-use,
/// surrogate or unassigned category.
pub(crate) fn printable(c: char) -> bool {
    use GeneralCategory::{
        Control, Format, LineSeparator, ParagraphSeparator, PrivateUse, SpaceSeparator, Surrogate,
        Unassigned,
    };

    c == ' '
        || !matches!(
            get_general_category(c),
            Control
                | Format
                | LineSeparator
                | ParagraphSeparator
                | PrivateUse
                | SpaceSeparator
                | Surrogate
                | Unassigned
        )
}

/// The server keeps printable Unicode characters and ASCII space.
fn consumer_label(value: &str) -> String {
    let text: String = value.chars().filter(|&c| printable(c)).collect();
    let text = text.trim();
    if text.is_empty() || text == "-" {
        return String::new();
    }
    text.chars().take(CONSUMER_MAX_CHARS).collect()
}

/// The consumer a body names, read by the label rule; empty when it names none.
fn consumer_value(value: &Value) -> String {
    match value {
        Value::String(text) => consumer_label(text),
        Value::Number(number) if !number.as_str().contains(['.', 'e', 'E']) => {
            consumer_label(number.as_str())
        }
        _ => String::new(),
    }
}

pub(crate) fn request_id() -> String {
    uuid::Uuid::new_v4().to_string()
}

fn valid_operation(op: &str) -> bool {
    op.contains('.')
        && op.split('.').all(|part| {
            part.as_bytes().first().is_some_and(u8::is_ascii_alphabetic)
                && part.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
        })
}

pub(crate) fn pacing_delay(hint: Option<f64>, budget: Duration) -> Duration {
    let seconds = hint.filter(|s| s.is_finite()).unwrap_or(1.0).max(0.0);
    // A shorter wait would resend before the server asked us to.
    Duration::try_from_secs_f64(seconds)
        .ok()
        .filter(|delay| *delay <= budget)
        .unwrap_or_default()
}

fn env_value(name: &str) -> Option<String> {
    env::var(name).ok().filter(|v| !v.trim().is_empty())
}

impl fmt::Debug for Client {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if let Some(context) = &self.run_context {
            return f
                .debug_struct("Client")
                .field("run_id", &context.id())
                .finish_non_exhaustive();
        }
        f.debug_struct("Client")
            .field("base_url", &self.base_url)
            .field("identity", &self.identity)
            .finish_non_exhaustive()
    }
}

impl fmt::Debug for ClientBuilder {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        // An unvalidated URL can contain credentials, so omit it along with the token.
        f.debug_struct("ClientBuilder")
            .field("identity", &self.identity)
            .field("consumer", &self.consumer)
            .field("timeout", &self.timeout)
            .finish_non_exhaustive()
    }
}

/// The error for a request that asked `op` for another time and got an answer with no
/// past-time coverage block, one whose `clock` is set: a server that did not read the
/// time field served today's state. Some operations answer a present-time block on every
/// request, so the block alone proves nothing. `None` for an operation whose answer never
/// carries the block, a request with no time field, and an answer for that time.
fn past_time_not_answered(op: &str, request: &Value, answer: &[u8]) -> Option<Error> {
    let (_, fields, block) = crate::wire_models::PAST_TIME_OPS
        .iter()
        .find(|(name, _, _)| *name == op)?;
    let sent: Vec<&str> = fields
        .iter()
        .copied()
        .filter(|field| request.get(field).is_some_and(|value| !value.is_null()))
        .collect();
    if sent.is_empty() {
        return None;
    }
    let answer: Value = decode_answer(answer).ok()?;
    let clock = answer.get(block).and_then(|value| value.get("clock"));
    if clock.is_some_and(|value| !value.is_null()) {
        return None;
    }
    Some(Error::PastTimeNotAnswered {
        op: op.into(),
        fields: sent.join(", "),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_timeout_matches_python_and_can_be_overridden() {
        let builder = Client::builder("org", "ns", "bot");
        assert_eq!(builder.timeout, Duration::from_secs(60));
        assert_eq!(
            builder.timeout(Duration::from_secs(2)).timeout,
            Duration::from_secs(2)
        );
    }

    #[test]
    fn consumer_labels_drop_control_characters_and_are_bounded() {
        assert_eq!(consumer_label("  crm\u{b}\n "), "crm");
        assert_eq!(consumer_label(&"x".repeat(80)), "x".repeat(64));
        assert_eq!(consumer_label("a\u{a0}\u{2028}b"), "ab");
        assert_eq!(consumer_label("a b"), "a b");
        for blank in ["", " \t ", "-"] {
            assert_eq!(consumer_label(blank), "");
        }
        assert_eq!(consumer_value(&json!(7)), "7");
        assert_eq!(consumer_value(&json!(null)), "");
        assert_eq!(consumer_value(&json!(true)), "");
    }

    #[test]
    fn executable_names_strip_only_the_platform_suffix() {
        for (program, extension, expected) in [
            ("myapp.exe", "exe", "sdk-rust:myapp"),
            ("APP.EXE", "exe", "sdk-rust:APP"),
            ("myapp.ExE", "exe", "sdk-rust:myapp"),
            ("机器人.EXE", "exe", "sdk-rust:机器人"),
            ("myapp", "exe", "sdk-rust:myapp"),
            ("myapp.", "", "sdk-rust:myapp."),
            ("myapp.exe", "", "sdk-rust:myapp.exe"),
            ("APP.EXE", "", "sdk-rust:APP.EXE"),
            ("", "", "sdk-rust:bot"),
        ] {
            assert_eq!(agent_name_for(program, extension), expected);
        }
    }

    #[test]
    fn a_blank_agent_is_named_after_the_program() {
        let named = Client::builder(" ", " ", " \t").build().unwrap();
        let agent = named.identity["agent"].as_str().unwrap();
        assert!(agent.starts_with("sdk-rust:"));
        assert_ne!(agent, "sdk-rust:");
        assert_eq!(named.identity["org"], "");
        assert_eq!(named.identity["namespace"], "");
        let client = Client::builder("org", "ns", "").build().unwrap();
        assert_eq!(client.identity["agent"], agent);
        assert_eq!(client.identity["org"], "org");
    }

    #[tokio::test]
    async fn rate_state_updates_capacity_and_ignores_incomplete_readings() {
        let client = Client::builder("org", "ns", "bot")
            .api_key("")
            .build()
            .unwrap();
        for (limit, remaining, reset, expected) in [
            ("10", "0", "10", Duration::from_secs(1)),
            ("10", "1", "10", Duration::ZERO),
            ("0", "0", "10", Duration::from_secs(5)),
            ("10", "-1", "-10", Duration::ZERO),
        ] {
            let mut headers = HeaderMap::new();
            for (key, value) in [
                ("x-ratelimit-limit", limit),
                ("x-ratelimit-remaining", remaining),
                ("x-ratelimit-reset", reset),
            ] {
                headers.insert(key, value.parse().unwrap());
            }
            client.record_rate_state("memory.get", &headers).await;
            assert_eq!(client.rate_state.lock().await["memory.get"], expected);
            assert!(!client.rate_state.lock().await.contains_key("memory.search"));
            headers.insert("x-ratelimit-reset", "invalid".parse().unwrap());
            client.record_rate_state("memory.get", &headers).await;
            assert_eq!(client.rate_state.lock().await["memory.get"], expected);
            headers.remove("x-ratelimit-reset");
            client.record_rate_state("memory.get", &headers).await;
            assert_eq!(client.rate_state.lock().await["memory.get"], expected);
        }
    }

    #[test]
    fn pacing_waits_for_the_hint_only_when_it_fits() {
        for (hint, budget, expected) in [
            (None, 15, 1),
            (None, 0, 0),
            (Some(61.0), 15, 0),
            (Some(60.0), 60, 60),
            (Some(8.0), 15, 8),
            (Some(30.0), 2, 0),
            (Some(0.0), 15, 0),
            (Some(1.0), 0, 0),
            (Some(-1.0), 15, 0),
            (Some(f64::NAN), 15, 1),
            (Some(f64::MAX), 15, 0),
        ] {
            assert_eq!(
                pacing_delay(hint, Duration::from_secs(budget)),
                Duration::from_secs(expected)
            );
        }
    }
}
