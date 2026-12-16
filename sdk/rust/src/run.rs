use std::{
    collections::{HashMap, HashSet},
    fmt,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex, MutexGuard,
    },
};

use serde_json::Value;

use crate::{
    CallFailure, CallOptions, CallResult, Client, Error, Integer, RunBeginInput, RunBeginOutput,
    RunCompleteInput, RunCompleteInputOutcome, RunCompleteInputRetain, RunCompleteInputStatus,
    RunCompleteOutput, RunReflection,
};

/// Local lifecycle state, not the server's stored status.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[non_exhaustive]
pub enum RunState {
    Active,
    Closing,
    Closed,
    /// Sending began, but this handle did not confirm completion. Do not resend.
    CompletionUnknown,
    /// The active owner was dropped without submitting completion.
    Abandoned,
}

#[derive(Default)]
struct OrderedKeys {
    order: Vec<String>,
    seen: HashSet<String>,
}

impl OrderedKeys {
    fn extend(&mut self, keys: impl IntoIterator<Item = impl AsRef<str>>) {
        for key in keys {
            let key = key.as_ref().trim();
            if !key.is_empty() && self.seen.insert(key.to_owned()) {
                self.order.push(key.to_owned());
            }
        }
    }
}

struct Ledger {
    state: RunState,
    in_flight: usize,
    used: OrderedKeys,
    delivered: Option<OrderedKeys>,
}

pub(crate) struct RunContext {
    run_id: String,
    ledger: Mutex<Ledger>,
}

impl RunContext {
    fn new(run_id: String) -> Self {
        Self {
            run_id,
            ledger: Mutex::new(Ledger {
                state: RunState::Active,
                in_flight: 0,
                used: OrderedKeys::default(),
                delivered: None,
            }),
        }
    }

    fn ledger(&self) -> MutexGuard<'_, Ledger> {
        self.ledger.lock().expect("run ledger lock poisoned")
    }

    pub(crate) fn id(&self) -> &str {
        &self.run_id
    }

    pub(crate) fn state(&self) -> RunState {
        self.ledger().state
    }

    pub(crate) fn admit(self: &Arc<Self>) -> Result<RunPermit, CallFailure> {
        let mut ledger = self.ledger();
        if ledger.state != RunState::Active {
            return Err(Error::Input(format!("run is {:?}", ledger.state)).into());
        }
        ledger.in_flight += 1;
        Ok(RunPermit {
            _lease: Arc::new(RunLease(self.clone())),
        })
    }
}

impl fmt::Debug for RunContext {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let ledger = self.ledger();
        f.debug_struct("RunContext")
            .field("run_id", &self.run_id)
            .field("state", &ledger.state)
            .field("in_flight", &ledger.in_flight)
            .field("used_count", &ledger.used.order.len())
            .finish()
    }
}

/// Clones retain one admission until the last lease drops.
#[derive(Clone)]
pub(crate) struct RunPermit {
    _lease: Arc<RunLease>,
}

struct RunLease(Arc<RunContext>);

impl Drop for RunLease {
    fn drop(&mut self) {
        self.0.ledger().in_flight -= 1;
    }
}

/// Completion parameters. Identity and run ID come from the successful begin.
#[derive(Clone)]
#[non_exhaustive]
pub struct RunFinishOptions {
    input: RunCompleteInput,
}

impl RunFinishOptions {
    fn new(status: RunCompleteInputStatus) -> Self {
        Self {
            input: RunCompleteInput::new("", status).confidence(0.0).weight(1),
        }
    }

    pub fn completed() -> Self {
        Self::new(RunCompleteInputStatus::Completed)
    }

    pub fn failed() -> Self {
        Self::new(RunCompleteInputStatus::Failed)
    }

    pub fn cancelled() -> Self {
        Self::new(RunCompleteInputStatus::Cancelled)
    }

    pub fn final_response(mut self, text: impl Into<String>) -> Self {
        self.input.final_response = Some(text.into());
        self
    }

    pub fn confidence(mut self, value: f64) -> Self {
        self.input.confidence = Some(value);
        self
    }

    pub fn outcome(mut self, value: RunCompleteInputOutcome) -> Self {
        self.input.outcome = Some(value);
        self
    }

    pub fn weight(mut self, value: impl Into<Integer>) -> Self {
        self.input.weight = Some(value.into());
        self
    }

    /// Overrides the server's elapsed duration. Values must fit in a `u64`.
    /// When omitted or zero, the server measures from the run's original start.
    pub fn duration_ms(mut self, value: impl Into<Integer>) -> Self {
        self.input.duration_ms = Some(value.into());
        self
    }

    pub fn metadata(mut self, value: HashMap<String, Value>) -> Self {
        self.input.metadata = Some(value);
        self
    }

    pub fn reflection(mut self, value: RunReflection) -> Self {
        self.input.reflection = Some(Some(value));
        self
    }

    pub fn retain(mut self, value: RunCompleteInputRetain) -> Self {
        self.input.retain = Some(value);
        self
    }

    /// Overrides accumulated reliance, including when explicitly empty.
    pub fn memories_used(mut self, keys: impl IntoIterator<Item = impl Into<String>>) -> Self {
        self.input.memories_used = Some(keys.into_iter().map(Into::into).collect());
        self
    }
}

impl fmt::Debug for RunFinishOptions {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RunFinishOptions")
            .field("status", &self.input.status)
            .field(
                "used_count",
                &self.input.memories_used.as_ref().map(Vec::len),
            )
            .finish_non_exhaustive()
    }
}

/// Original completion response and keys excluded by the local delivered constraint.
#[non_exhaustive]
pub struct RunCompletion {
    pub result: CallResult<RunCompleteOutput>,
    pub filtered_out: Vec<String>,
}

impl RunCompletion {
    fn copy(&self) -> Self {
        Self {
            result: CallResult {
                data: self.result.data.clone(),
                metadata: self.result.metadata.clone(),
            },
            filtered_out: self.filtered_out.clone(),
        }
    }
}

impl fmt::Debug for RunCompletion {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RunCompletion")
            .field("run_id", &self.result.data.run_id)
            .field("filtered_count", &self.filtered_out.len())
            .finish_non_exhaustive()
    }
}

/// Begin recovery material. The server may have replaced the requested ID.
#[non_exhaustive]
pub struct RunStartError {
    pub requested_run_id: String,
    pub input: Box<RunBeginInput>,
    /// Retry the saved input with these options to preserve the original replay key.
    pub call: Box<CallOptions>,
    /// Decoded begin response when the server answered but its ID cannot bind a handle.
    /// `None` does not prove that the server did not create the run.
    pub started: Option<Box<CallResult<RunBeginOutput>>>,
    pub failure: CallFailure,
}

impl fmt::Debug for RunStartError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RunStartError")
            .field("requested_run_id", &self.requested_run_id)
            .field("category", &self.failure.error.category())
            .field("started", &self.started.is_some())
            .finish_non_exhaustive()
    }
}

impl fmt::Display for RunStartError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.started.is_some() {
            write!(
                f,
                "run begin returned an unusable ID ({})",
                self.failure.error.category()
            )
        } else {
            write!(f, "run begin failed ({})", self.failure.error.category())
        }
    }
}

impl std::error::Error for RunStartError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(&self.failure)
    }
}

/// Local refusal or the exact prepared completion and its call failure.
#[non_exhaustive]
pub enum RunFinishError {
    Busy {
        in_flight: usize,
    },
    State {
        state: RunState,
    },
    Input {
        error: Error,
    },
    Call {
        input: Box<RunCompleteInput>,
        failure: CallFailure,
    },
}

impl From<Error> for RunFinishError {
    fn from(error: Error) -> Self {
        Self::Input { error }
    }
}

impl fmt::Debug for RunFinishError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Busy { in_flight } => f
                .debug_struct("Busy")
                .field("in_flight", in_flight)
                .finish(),
            Self::State { state } => f.debug_struct("State").field("state", state).finish(),
            Self::Input { error } => f
                .debug_struct("Input")
                .field("category", &error.category())
                .finish(),
            Self::Call { input, failure } => f
                .debug_struct("Call")
                .field("run_id", &input.run_id)
                .field("category", &failure.error.category())
                .finish_non_exhaustive(),
        }
    }
}

impl fmt::Display for RunFinishError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Busy { in_flight } => write!(f, "run has {in_flight} unfinished calls"),
            Self::State { state } => write!(f, "run is {state:?}"),
            Self::Input { .. } => f.write_str("invalid run completion parameters"),
            Self::Call { failure, .. } => {
                write!(f, "run completion failed ({})", failure.error.category())
            }
        }
    }
}

impl std::error::Error for RunFinishError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Input { error } => Some(error),
            Self::Call { failure, .. } => Some(failure),
            _ => None,
        }
    }
}

/// Owns one run. Drop never sends completion and disables new bound-client calls.
///
/// Finish only after joining calls and ending or dropping streams. An unknown
/// completion must be inspected through the original client, not resubmitted.
pub struct RunHandle {
    started: CallResult<RunBeginOutput>,
    client: Client,
    lifecycle: Client,
    context: Arc<RunContext>,
    pending: Option<RunCompleteInput>,
    completion: Option<RunCompletion>,
}

impl fmt::Debug for RunHandle {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RunHandle")
            .field("run_id", &self.id())
            .field("state", &self.state())
            .finish_non_exhaustive()
    }
}

impl Client {
    pub async fn start_run(&self, goal: impl Into<String>) -> Result<RunHandle, RunStartError> {
        self.start_run_with_options(RunBeginInput::new(goal), CallOptions::default())
            .await
    }

    pub async fn start_run_with_options(
        &self,
        mut input: RunBeginInput,
        mut call: CallOptions,
    ) -> Result<RunHandle, RunStartError> {
        let lifecycle = self.lifecycle_client(&input);
        let identity = lifecycle.effective_identity();
        input.org = effective_string(identity, "org").or(input.org);
        input.namespace = effective_string(identity, "namespace")
            .filter(|value| !value.is_empty())
            .or(input.namespace);
        input.agent = effective_string(identity, "agent").or(input.agent);
        input.user_id = Some(effective_string(identity, "user_id").unwrap_or_else(|| "-".into()));
        input.session_id =
            Some(effective_string(identity, "session_id").unwrap_or_else(|| "-".into()));
        prepare_run_id(&mut input);
        call.idempotency_key
            .get_or_insert_with(crate::client::request_id);
        let requested_run_id = input.run_id.clone().expect("prepared run ID");
        let fail = |failure| RunStartError {
            requested_run_id: requested_run_id.clone(),
            input: Box::new(input.clone()),
            call: Box::new(call.clone()),
            started: None,
            failure,
        };
        if !valid_run_id(&requested_run_id) {
            return Err(fail(
                Error::Input(
                    "run ID must be canonical printable ASCII within 1..=128 characters".into(),
                )
                .into(),
            ));
        }
        let _permit = self.run_permit().map_err(fail)?;
        let started = lifecycle
            .run_begin_with_options(input.clone(), call.clone())
            .await
            .map_err(fail)?;
        if !valid_run_id(&started.data.run_id) {
            return Err(RunStartError {
                requested_run_id,
                input: Box::new(input),
                call: Box::new(call),
                failure: CallFailure {
                    error: Error::Protocol {
                        status: started.metadata.status.expect("begin response status"),
                        source: <serde_json::Error as serde::de::Error>::custom(
                            "returned run ID must be canonical printable ASCII within 1..=128 characters",
                        ),
                    },
                    metadata: Some(Box::new(started.metadata.clone())),
                },
                started: Some(Box::new(started)),
            });
        }
        let context = Arc::new(RunContext::new(started.data.run_id.clone()));
        Ok(RunHandle {
            client: lifecycle.bind_run(context.clone()),
            lifecycle,
            context,
            started,
            pending: None,
            completion: None,
        })
    }
}

pub(crate) fn prepare_run_id(input: &mut RunBeginInput) {
    input.run_id = Some(match input.run_id.as_deref().map(str::trim) {
        None | Some("" | "-") => uuid::Uuid::new_v4().to_string(),
        Some(id) => id.to_owned(),
    });
}

fn valid_run_id(id: &str) -> bool {
    (1..=128).contains(&id.len())
        && id != "-"
        && id == id.trim()
        && id.bytes().all(|byte| (32..=126).contains(&byte))
}

fn effective_string(identity: &Value, field: &str) -> Option<String> {
    identity
        .get(field)
        .and_then(Value::as_str)
        .map(str::to_owned)
}

impl RunHandle {
    pub fn id(&self) -> &str {
        self.context.id()
    }

    pub fn started(&self) -> &CallResult<RunBeginOutput> {
        &self.started
    }

    pub fn client(&self) -> &Client {
        &self.client
    }

    pub fn state(&self) -> RunState {
        self.context.state()
    }

    pub fn completion(&self) -> Option<&RunCompletion> {
        self.completion.as_ref()
    }

    pub fn pending_completion(&self) -> Option<&RunCompleteInput> {
        matches!(
            self.state(),
            RunState::Closing | RunState::CompletionUnknown
        )
        .then_some(self.pending.as_ref())
        .flatten()
    }

    pub fn used(
        &self,
        keys: impl IntoIterator<Item = impl AsRef<str>>,
    ) -> Result<(), RunFinishError> {
        let mut prepared = OrderedKeys::default();
        prepared.extend(keys);
        let mut ledger = self.context.ledger();
        require_active(&ledger)?;
        ledger.used.extend(&prepared.order);
        Ok(())
    }

    /// Even an empty call activates the delivered constraint.
    pub fn delivered(
        &self,
        keys: impl IntoIterator<Item = impl AsRef<str>>,
    ) -> Result<(), RunFinishError> {
        let mut prepared = OrderedKeys::default();
        prepared.extend(keys);
        let mut ledger = self.context.ledger();
        require_active(&ledger)?;
        ledger
            .delivered
            .get_or_insert_with(OrderedKeys::default)
            .extend(&prepared.order);
        Ok(())
    }

    pub async fn complete(
        &mut self,
        text: impl Into<String>,
    ) -> Result<RunCompletion, RunFinishError> {
        self.finish_with_options(
            RunFinishOptions::completed().final_response(text),
            CallOptions::default(),
        )
        .await
    }

    pub async fn fail(&mut self) -> Result<RunCompletion, RunFinishError> {
        self.finish_with_options(RunFinishOptions::failed(), CallOptions::default())
            .await
    }

    pub async fn cancel(&mut self) -> Result<RunCompletion, RunFinishError> {
        self.finish_with_options(RunFinishOptions::cancelled(), CallOptions::default())
            .await
    }

    pub async fn finish_with_options(
        &mut self,
        options: RunFinishOptions,
        call: CallOptions,
    ) -> Result<RunCompletion, RunFinishError> {
        let attempt = self.prepare_finish(options, &call)?;
        let result = self
            .lifecycle
            .call_with_submission("run.complete", attempt.input(), call, attempt.submission())
            .await;
        self.resolve_finish(attempt, result)
    }

    pub(crate) fn prepare_finish(
        &mut self,
        options: RunFinishOptions,
        call: &CallOptions,
    ) -> Result<RunFinishAttempt, RunFinishError> {
        call.validate(false)?;
        let mut input = options.input;
        input.run_id = self.id().to_owned();
        let identity = self.lifecycle.effective_identity();
        input.org = effective_string(identity, "org");
        input.namespace = effective_string(identity, "namespace").filter(|v| !v.is_empty());
        input.user_id = Some(effective_string(identity, "user_id").unwrap_or_else(|| "-".into()));
        input.session_id =
            Some(effective_string(identity, "session_id").unwrap_or_else(|| "-".into()));
        validate_finish(&input)?;
        let override_keys = input.memories_used.take().map(|keys| {
            let mut normalized = OrderedKeys::default();
            normalized.extend(keys);
            normalized.order
        });
        let mut ledger = self.context.ledger();
        require_active(&ledger)?;
        if ledger.in_flight != 0 {
            return Err(RunFinishError::Busy {
                in_flight: ledger.in_flight,
            });
        }
        let (used, filtered_out): (Vec<_>, Vec<_>) = override_keys
            .unwrap_or_else(|| ledger.used.order.clone())
            .into_iter()
            .partition(|key| {
                ledger
                    .delivered
                    .as_ref()
                    .is_none_or(|delivered| delivered.seen.contains(key))
            });
        if used.len() > 500 {
            return Err(Error::Input("memories_used permits at most 500 keys".into()).into());
        }
        if input.outcome.is_none() {
            input.outcome = match input.status {
                RunCompleteInputStatus::Failed => Some(RunCompleteInputOutcome::Negative),
                RunCompleteInputStatus::Completed if !used.is_empty() => {
                    Some(RunCompleteInputOutcome::Positive)
                }
                _ => None,
            };
        }
        input.memories_used = Some(used);
        serde_json::to_vec(&input)
            .map_err(|_| Error::Input("cannot encode run completion".into()))?;
        self.pending = Some(input.clone());
        ledger.state = RunState::Closing;
        Ok(RunFinishAttempt {
            input,
            filtered_out,
            context: self.context.clone(),
            submitted: Arc::new(AtomicBool::new(false)),
            resolved: false,
        })
    }

    pub(crate) fn resolve_finish(
        &mut self,
        mut attempt: RunFinishAttempt,
        result: Result<CallResult<RunCompleteOutput>, CallFailure>,
    ) -> Result<RunCompletion, RunFinishError> {
        match result {
            Ok(result) => {
                attempt.context.ledger().state = RunState::Closed;
                attempt.resolved = true;
                self.pending = None;
                let completion = RunCompletion {
                    result,
                    filtered_out: std::mem::take(&mut attempt.filtered_out),
                };
                self.completion = Some(completion.copy());
                Ok(completion)
            }
            Err(failure) => {
                attempt.rollback();
                Err(RunFinishError::Call {
                    input: Box::new(attempt.input.clone()),
                    failure,
                })
            }
        }
    }
}

impl Drop for RunHandle {
    fn drop(&mut self) {
        let mut ledger = self.context.ledger();
        if ledger.state == RunState::Active {
            ledger.state = RunState::Abandoned;
        }
    }
}

pub(crate) struct RunFinishAttempt {
    input: RunCompleteInput,
    filtered_out: Vec<String>,
    context: Arc<RunContext>,
    submitted: Arc<AtomicBool>,
    resolved: bool,
}

impl RunFinishAttempt {
    pub(crate) fn input(&self) -> &RunCompleteInput {
        &self.input
    }

    pub(crate) fn submission(&self) -> Arc<AtomicBool> {
        self.submitted.clone()
    }

    fn rollback(&mut self) {
        if !self.resolved {
            self.context.ledger().state = if self.submitted.load(Ordering::Acquire) {
                RunState::CompletionUnknown
            } else {
                RunState::Active
            };
            self.resolved = true;
        }
    }
}

impl Drop for RunFinishAttempt {
    fn drop(&mut self) {
        self.rollback();
    }
}

fn require_active(ledger: &Ledger) -> Result<(), RunFinishError> {
    if ledger.state == RunState::Active {
        Ok(())
    } else {
        Err(RunFinishError::State {
            state: ledger.state,
        })
    }
}

fn text_limit(value: &str, field: &str, min: usize, max: usize) -> Result<(), Error> {
    if !(min..=max).contains(&value.chars().count()) {
        return Err(Error::Input(format!(
            "{field} must contain {min}..={max} characters"
        )));
    }
    Ok(())
}

fn confidence(value: Option<f64>, field: &str) -> Result<(), Error> {
    if value.is_some_and(|value| !value.is_finite() || !(0.0..=1.0).contains(&value)) {
        return Err(Error::Input(format!(
            "{field} must be finite and within 0..=1"
        )));
    }
    Ok(())
}

fn integer_range(value: &Integer, field: &str, min: u64, max: u64) -> Result<(), Error> {
    let encoded =
        serde_json::to_value(value).map_err(|_| Error::Input(format!("cannot encode {field}")))?;
    let in_range = encoded
        .as_u64()
        .is_some_and(|number| (min..=max).contains(&number));
    if !in_range {
        return Err(Error::Input(format!(
            "{field} is outside its allowed range"
        )));
    }
    Ok(())
}

fn validate_finish(input: &RunCompleteInput) -> Result<(), Error> {
    text_limit(&input.run_id, "run_id", 1, 128)?;
    if let Some(text) = &input.final_response {
        text_limit(text, "final_response", 0, 8000)?;
    }
    confidence(input.confidence, "confidence")?;
    if let Some(value) = &input.weight {
        integer_range(value, "weight", 1, 100)?;
    }
    if let Some(value) = &input.duration_ms {
        integer_range(value, "duration_ms", 0, u64::MAX)?;
    }
    if let Some(Some(reflection)) = &input.reflection {
        confidence(reflection.confidence, "reflection.confidence")?;
        for list in [
            &reflection.what_worked,
            &reflection.what_failed,
            &reflection.assumptions,
            &reflection.lessons,
            &reflection.improvements,
        ] {
            if list.as_ref().is_some_and(|list| list.len() > 20) {
                return Err(Error::Input(
                    "reflection lists permit at most 20 items".into(),
                ));
            }
        }
        if reflection
            .evidence
            .as_ref()
            .is_some_and(|list| list.len() > 50)
        {
            return Err(Error::Input(
                "reflection.evidence permits at most 50 items".into(),
            ));
        }
        let generalises = [&reflection.what_failed, &reflection.lessons]
            .into_iter()
            .flatten()
            .flatten()
            .any(|text| !text.trim().is_empty());
        let grounded = reflection
            .evidence
            .as_ref()
            .is_some_and(|keys| keys.iter().any(|key| !key.trim().is_empty()));
        if generalises && !grounded {
            return Err(Error::Input("reflection lessons require evidence".into()));
        }
        if let Some(value) = &reflection.expires_in_days {
            integer_range(value, "reflection.expires_in_days", 0, 3650)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn handle() -> RunHandle {
        let lifecycle = Client::builder("org", "ns", "agent")
            .api_key("test-token")
            .build()
            .unwrap();
        let context = Arc::new(RunContext::new("run".into()));
        RunHandle {
            client: lifecycle.bind_run(context.clone()),
            lifecycle,
            context,
            started: CallResult {
                data: serde_json::from_value(json!({"run_id":"run", "started_at":"start"}))
                    .unwrap(),
                metadata: crate::CallMetadata::new("start", 1),
            },
            pending: None,
            completion: None,
        }
    }

    #[test]
    fn permit_clones_hold_one_admission_until_the_last_drop() {
        let mut run = handle();
        let permit = run.context.admit().unwrap();
        let worker_lease = permit.clone();
        assert_eq!(run.context.ledger().in_flight, 1);
        drop(permit);
        assert!(matches!(
            run.prepare_finish(RunFinishOptions::completed(), &CallOptions::default()),
            Err(RunFinishError::Busy { in_flight: 1 })
        ));
        drop(worker_lease);
        assert_eq!(run.context.ledger().in_flight, 0);
        let attempt = run
            .prepare_finish(RunFinishOptions::completed(), &CallOptions::default())
            .unwrap();
        assert_eq!(run.state(), RunState::Closing);
        assert!(run.context.admit().is_err());
        assert!(run.used(["late"]).is_err());
        assert!(run.delivered(["late"]).is_err());
        assert!(run.pending_completion().is_some());
        drop(attempt);
        assert_eq!(run.state(), RunState::Active);
        assert!(run.pending_completion().is_none());
    }

    #[test]
    fn finish_drop_and_failures_use_submission_not_metadata() {
        for submitted in [false, true] {
            for cancelled in [false, true] {
                let mut run = handle();
                run.used(["key"]).unwrap();
                let attempt = run
                    .prepare_finish(
                        RunFinishOptions::completed().final_response("answer"),
                        &CallOptions::default(),
                    )
                    .unwrap();
                attempt.submission().store(submitted, Ordering::Release);
                if cancelled {
                    drop(attempt);
                } else {
                    let failure = CallFailure {
                        error: Error::Credentials {
                            message: "private-token".into(),
                            retryable: true,
                        },
                        metadata: None,
                    };
                    let error = run.resolve_finish(attempt, Err(failure)).unwrap_err();
                    assert!(matches!(error, RunFinishError::Call { .. }));
                    assert!(!format!("{error:?}").contains("private-token"));
                }
                assert_eq!(
                    run.state(),
                    if submitted {
                        RunState::CompletionUnknown
                    } else {
                        RunState::Active
                    }
                );
                assert_eq!(run.pending_completion().is_some(), submitted);
                if !submitted {
                    let retried = run
                        .prepare_finish(
                            RunFinishOptions::completed().final_response("corrected"),
                            &CallOptions::default(),
                        )
                        .unwrap();
                    assert_eq!(retried.input().memories_used.as_ref().unwrap(), &["key"]);
                    drop(retried);
                }
            }
        }
    }

    #[test]
    fn abandoned_owner_blocks_new_calls_but_keeps_existing_lease() {
        let run = handle();
        let context = run.context.clone();
        let permit = context.admit().unwrap();
        drop(run);
        assert_eq!(context.state(), RunState::Abandoned);
        assert_eq!(context.ledger().in_flight, 1);
        assert!(context.admit().is_err());
        drop(permit);
        assert_eq!(context.ledger().in_flight, 0);
        assert_eq!(context.state(), RunState::Abandoned);
    }

    #[test]
    fn run_ids_require_canonical_printable_ascii() {
        for (id, valid) in [
            ("run", true),
            (" run ", false),
            ("run with space", true),
            ("", false),
            ("-", false),
            ("run\nbad", false),
            ("run\u{00e9}", false),
            ("run\u{007f}", false),
        ] {
            assert_eq!(valid_run_id(id), valid);
        }
        assert!(valid_run_id(&"x".repeat(128)));
        assert!(!valid_run_id(&"x".repeat(129)));
    }
}
