use std::fmt;

use super::{outside_runtime, Client};
use crate::{
    CallOptions, CallResult, RunBeginInput, RunBeginOutput, RunCompleteInput, RunCompletion,
    RunFinishError, RunFinishOptions, RunStartError, RunState,
};

/// Owns a synchronous run using the async handle's lifecycle and accounting.
///
/// Finish after joining calls and ending or dropping streams. Drop never sends
/// completion. Calls require a thread outside Tokio, as with [`Client`].
pub struct RunHandle {
    inner: crate::RunHandle,
    client: Client,
}

impl Client {
    /// Begin a run and bind all calls made through its client.
    pub fn start_run(&self, goal: impl Into<String>) -> Result<RunHandle, RunStartError> {
        self.start_run_with_options(RunBeginInput::new(goal), CallOptions::default())
    }

    /// Begin with explicit identity overrides and per-call controls.
    pub fn start_run_with_options(
        &self,
        mut input: RunBeginInput,
        mut call: CallOptions,
    ) -> Result<RunHandle, RunStartError> {
        crate::run::prepare_run_id(&mut input);
        call.idempotency_key
            .get_or_insert_with(crate::client::request_id);
        let recovery = input.clone();
        let recovery_call = call.clone();
        let inner = self
            .submit(
                move |client| async move { Ok(client.start_run_with_options(input, call).await) },
            )
            .map_err(|failure| RunStartError {
                requested_run_id: recovery.run_id.clone().expect("prepared run ID"),
                input: Box::new(recovery),
                call: Box::new(recovery_call),
                started: None,
                failure,
            })??;
        let client = Client {
            template: inner.client().clone(),
            ..self.clone()
        };
        Ok(RunHandle { inner, client })
    }
}

impl RunHandle {
    pub fn id(&self) -> &str {
        self.inner.id()
    }

    pub fn started(&self) -> &CallResult<RunBeginOutput> {
        self.inner.started()
    }

    /// The existing synchronous client, bound to this run and its effective identity.
    pub fn client(&self) -> &Client {
        &self.client
    }

    pub fn state(&self) -> RunState {
        self.inner.state()
    }

    pub fn completion(&self) -> Option<&RunCompletion> {
        self.inner.completion()
    }

    pub fn pending_completion(&self) -> Option<&RunCompleteInput> {
        self.inner.pending_completion()
    }

    pub fn used(
        &self,
        keys: impl IntoIterator<Item = impl AsRef<str>>,
    ) -> Result<(), RunFinishError> {
        self.inner.used(keys)
    }

    /// Even an empty call activates the delivered constraint.
    pub fn delivered(
        &self,
        keys: impl IntoIterator<Item = impl AsRef<str>>,
    ) -> Result<(), RunFinishError> {
        self.inner.delivered(keys)
    }

    pub fn complete(&mut self, text: impl Into<String>) -> Result<RunCompletion, RunFinishError> {
        self.finish_with_options(
            RunFinishOptions::completed().final_response(text),
            CallOptions::default(),
        )
    }

    pub fn fail(&mut self) -> Result<RunCompletion, RunFinishError> {
        self.finish_with_options(RunFinishOptions::failed(), CallOptions::default())
    }

    pub fn cancel(&mut self) -> Result<RunCompletion, RunFinishError> {
        self.finish_with_options(RunFinishOptions::cancelled(), CallOptions::default())
    }

    pub fn finish_with_options(
        &mut self,
        options: RunFinishOptions,
        call: CallOptions,
    ) -> Result<RunCompletion, RunFinishError> {
        outside_runtime()?;
        let attempt = self.inner.prepare_finish(options, &call)?;
        let (attempt, result) = self
            .client
            .submit_lifecycle(move |client| async move {
                let lifecycle = client.lifecycle_client(&RunBeginInput::new(""));
                let result = lifecycle
                    .call_with_submission(
                        "run.complete",
                        attempt.input(),
                        call,
                        attempt.submission(),
                    )
                    .await;
                Ok((attempt, result))
            })
            .map_err(|failure| RunFinishError::from(failure.error))?;
        self.inner.resolve_finish(attempt, result)
    }
}

impl fmt::Debug for RunHandle {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RunHandle")
            .field("run_id", &self.id())
            .field("state", &self.state())
            .finish_non_exhaustive()
    }
}

#[cfg(test)]
mod tests {
    use std::{
        io::{Read, Write},
        sync::{mpsc, Arc},
        thread,
        time::Duration,
    };

    use super::*;
    use crate::blocking::{Job, Worker};

    const WAIT: Duration = Duration::from_secs(5);

    fn read_body(socket: &mut std::net::TcpStream) -> (String, serde_json::Value) {
        socket.set_read_timeout(Some(WAIT)).unwrap();
        let mut headers = Vec::new();
        let mut byte = [0];
        while !headers.ends_with(b"\r\n\r\n") {
            socket.read_exact(&mut byte).unwrap();
            headers.push(byte[0]);
        }
        let headers = String::from_utf8(headers).unwrap();
        let length = headers
            .lines()
            .filter_map(|line| line.split_once(':'))
            .find(|(name, _)| name.eq_ignore_ascii_case("content-length"))
            .unwrap()
            .1
            .trim()
            .parse()
            .unwrap();
        let mut body = vec![0; length];
        socket.read_exact(&mut body).unwrap();
        (headers, serde_json::from_slice(&body).unwrap())
    }

    fn run_server(stream: bool) -> (RunHandle, thread::JoinHandle<()>) {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let peer = thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            read_body(&mut socket);
            let body = br#"{"run_id":"run","started_at":"started"}"#;
            write!(
                socket,
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            )
            .unwrap();
            socket.write_all(body).unwrap();
            drop(socket);
            if stream {
                let (mut socket, _) = listener.accept().unwrap();
                read_body(&mut socket);
                socket.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: 1000\r\n\r\n").unwrap();
                assert_eq!(socket.read(&mut [0]).unwrap(), 0);
            }
        });
        let run = Client::builder("org", "ns", "bot")
            .base_url(url)
            .api_key("token")
            .build()
            .unwrap()
            .start_run("task")
            .unwrap();
        (run, peer)
    }

    fn run() -> RunHandle {
        let (run, peer) = run_server(false);
        peer.join().unwrap();
        run
    }

    struct WorkerGate(Option<mpsc::Sender<()>>);

    impl WorkerGate {
        fn block(client: &Client) -> Self {
            let (entered, observed) = mpsc::channel();
            let (release, held) = mpsc::channel();
            let job: Job = Box::new(move |_| {
                entered.send(()).unwrap();
                held.recv_timeout(WAIT).unwrap();
                Box::pin(async {})
            });
            client.worker.sender.as_ref().unwrap().send(job).unwrap();
            observed.recv_timeout(WAIT).unwrap();
            Self(Some(release))
        }

        fn release(mut self) {
            self.0.take().unwrap().send(()).unwrap();
        }
    }

    impl Drop for WorkerGate {
        fn drop(&mut self) {
            if let Some(release) = self.0.take() {
                let _ = release.send(());
            }
        }
    }

    fn busy(run: &mut RunHandle) {
        assert!(matches!(
            run.inner
                .prepare_finish(RunFinishOptions::completed(), &CallOptions::default()),
            Err(RunFinishError::Busy { .. })
        ));
        assert_eq!(run.state(), RunState::Active);
    }

    fn idle(run: &mut RunHandle) {
        let attempt = run
            .inner
            .prepare_finish(RunFinishOptions::completed(), &CallOptions::default())
            .unwrap();
        assert_eq!(run.state(), RunState::Closing);
        drop(attempt);
        assert_eq!(run.state(), RunState::Active);
    }

    #[test]
    fn queued_job_is_admitted_before_worker_dispatch() {
        let mut run = run();
        let gate = WorkerGate::block(run.client());
        let permit = run.client.template.run_permit().unwrap();
        let receiver = run.client.enqueue(|_| async { Ok(()) }, permit).unwrap();
        busy(&mut run);
        gate.release();
        receiver.recv_timeout(WAIT).unwrap().unwrap();
        idle(&mut run);
    }

    #[test]
    fn owner_drop_preserves_accepted_queued_http_call_and_rejects_new_calls() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        listener.set_nonblocking(true).unwrap();
        let peer = thread::spawn(move || {
            for (op, body) in [
                ("run.begin", r#"{"run_id":"run","started_at":"started"}"#),
                (
                    "memory.ask",
                    r#"{"abstain":false,"source":"record","memory_keys":["key"]}"#,
                ),
            ] {
                let deadline = std::time::Instant::now() + WAIT;
                let mut socket = loop {
                    match listener.accept() {
                        Ok((socket, _)) => break socket,
                        Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                            if std::time::Instant::now() >= deadline {
                                return;
                            }
                            thread::park_timeout(Duration::from_millis(2));
                        }
                        Err(error) => panic!("accept failed: {error}"),
                    }
                };
                socket.set_nonblocking(false).unwrap();
                let (headers, _) = read_body(&mut socket);
                assert!(headers.starts_with(&format!("POST /v1/{op} ")));
                if op == "memory.ask" {
                    assert!(headers
                        .to_ascii_lowercase()
                        .contains("x-loom-run-id: run\r\n"));
                }
                write!(
                    socket,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                )
                .unwrap();
            }
        });
        let run = Client::builder("org", "ns", "bot")
            .base_url(url)
            .api_key("token")
            .build()
            .unwrap()
            .start_run("task")
            .unwrap();
        let bound = run.client().clone();
        let context = bound.template.run_context.as_ref().unwrap().clone();
        let gate = WorkerGate::block(&bound);
        let receiver = bound
            .enqueue(
                |client| async move {
                    client
                        .call::<serde_json::Value>(
                            "memory.ask",
                            &serde_json::json!({"query":"question"}),
                            CallOptions::default(),
                        )
                        .await
                },
                bound.template.run_permit().unwrap(),
            )
            .unwrap();
        drop(run);
        assert_eq!(context.state(), RunState::Abandoned);
        let rejected = bound
            .call::<serde_json::Value>("ops.health", &serde_json::json!({}), CallOptions::default())
            .unwrap_err();
        assert!(matches!(rejected.error, crate::Error::Input(_)));
        gate.release();
        let result = receiver.recv_timeout(WAIT).unwrap();
        peer.join().unwrap();
        assert_eq!(
            result.unwrap().data["memory_keys"],
            serde_json::json!(["key"])
        );
        assert_eq!(context.state(), RunState::Abandoned);
    }

    struct Disposed(mpsc::Sender<()>);

    impl Drop for Disposed {
        fn drop(&mut self) {
            let _ = self.0.send(());
        }
    }

    #[test]
    fn dropped_reply_receiver_does_not_release_queued_or_executing_job_admission() {
        let mut run = run();
        let gate = WorkerGate::block(run.client());
        let (started, observed) = mpsc::channel();
        let (release, held) = tokio::sync::oneshot::channel();
        let (disposed, dropped) = mpsc::channel();
        let receiver = run
            .client
            .enqueue(
                move |_| async move {
                    started.send(()).unwrap();
                    held.await.unwrap();
                    Ok(Disposed(disposed))
                },
                run.client.template.run_permit().unwrap(),
            )
            .unwrap();
        drop(receiver);
        busy(&mut run);
        gate.release();
        observed.recv_timeout(WAIT).unwrap();
        busy(&mut run);
        release.send(()).unwrap();
        dropped.recv_timeout(WAIT).unwrap();
        idle(&mut run);
    }

    #[test]
    fn rejected_queue_releases_admission_without_executing_job() {
        let mut run = run();
        let (sender, receiver) = tokio::sync::mpsc::unbounded_channel();
        drop(receiver);
        let rejected = Client {
            worker: Arc::new(Worker {
                sender: Some(sender),
                thread: None,
            }),
            ..run.client.clone()
        };
        let error = rejected.submit::<(), _, _>(|_| async {
            panic!("rejected job must not execute");
        });
        assert!(matches!(
            error.unwrap_err().error,
            crate::Error::Configuration(_)
        ));
        let error = rejected
            .start_run_with_options(
                RunBeginInput::new("nested"),
                CallOptions::default()
                    .idempotency_key("recovery-key")
                    .request_id("recovery-rid"),
            )
            .unwrap_err();
        assert!(matches!(
            error.failure.error,
            crate::Error::Configuration(_)
        ));
        assert_eq!(error.call.idempotency_key.as_deref(), Some("recovery-key"));
        assert_eq!(error.call.request_id.as_deref(), Some("recovery-rid"));
        assert!(error.started.is_none());
        assert!(error.failure.metadata.is_none());
        idle(&mut run);
    }

    #[test]
    fn queued_lifecycle_guard_rolls_back_only_when_accepted_job_is_destroyed() {
        let mut run = run();
        let gate = WorkerGate::block(run.client());
        let attempt = run
            .inner
            .prepare_finish(RunFinishOptions::completed(), &CallOptions::default())
            .unwrap();
        let (disposed, dropped) = mpsc::channel();
        let receiver = run
            .client
            .enqueue(
                move |_| async move {
                    drop(attempt);
                    Ok(Disposed(disposed))
                },
                None,
            )
            .unwrap();
        drop(receiver);
        assert_eq!(run.state(), RunState::Closing);
        assert!(run.client.template.run_permit().is_err());
        gate.release();
        dropped.recv_timeout(WAIT).unwrap();
        idle(&mut run);
    }

    #[test]
    fn stream_abort_retains_admission_until_async_owner_is_actually_destroyed() {
        let (mut run, peer) = run_server(true);
        let stream = run.client().assistant().stream("question").unwrap();
        let gate = WorkerGate::block(run.client());
        drop(stream);
        busy(&mut run);
        gate.release();
        peer.join().unwrap();
        // The worker cannot run this barrier during synchronous stream destruction.
        run.client.submit_lifecycle(|_| async { Ok(()) }).unwrap();
        idle(&mut run);
    }
}
