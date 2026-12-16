#![cfg(feature = "blocking")]

use std::{
    collections::HashMap,
    io::{Read, Write},
    net::{TcpListener, TcpStream},
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc::{self, Receiver},
        Arc,
    },
    thread,
    time::Duration,
};

use clickhouse_loom::{
    blocking::{Client, RunHandle},
    AssistantEvent, CallOptions, Error, MemorySetInput, RetryPolicy, RouteRequest, RunBeginInput,
    RunCompleteInputRetain, RunFinishError, RunFinishOptions, RunState,
};
use serde_json::{json, Value};

const WAIT: Duration = Duration::from_secs(5);

struct Request {
    path: String,
    headers: HashMap<String, String>,
    body: Value,
}

enum Response {
    Json(Value),
    Refusal(u16, Value),
    Stream(String),
    Hold(Value, Receiver<()>),
    Disconnect,
    StoreRun(String),
    CancelStoredRun,
    LostBegin(String),
    ReplayBegin,
}

struct Server {
    url: String,
    requests: Receiver<Request>,
    thread: thread::JoinHandle<()>,
    creations: Arc<AtomicUsize>,
}

fn read_request(socket: &mut TcpStream) -> Request {
    socket.set_read_timeout(Some(WAIT)).unwrap();
    socket.set_write_timeout(Some(WAIT)).unwrap();
    let mut headers = Vec::new();
    let mut byte = [0];
    while !headers.ends_with(b"\r\n\r\n") {
        socket.read_exact(&mut byte).unwrap();
        headers.push(byte[0]);
    }
    let headers = String::from_utf8(headers).unwrap();
    let mut lines = headers.lines();
    let path = lines
        .next()
        .unwrap()
        .split_whitespace()
        .nth(1)
        .unwrap()
        .into();
    let headers: HashMap<String, String> = lines
        .filter_map(|line| line.split_once(':'))
        .map(|(name, value)| (name.to_ascii_lowercase(), value.trim().into()))
        .collect();
    let length = headers
        .get("content-length")
        .map(|value| value.parse().unwrap())
        .unwrap_or(0);
    let mut body = vec![0; length];
    socket.read_exact(&mut body).unwrap();
    Request {
        path,
        headers,
        body: if body.is_empty() {
            Value::Null
        } else {
            serde_json::from_slice(&body).unwrap()
        },
    }
}

impl Server {
    fn new(responses: Vec<Response>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        Self::with_listener(listener, responses)
    }

    fn with_listener(listener: TcpListener, responses: Vec<Response>) -> Self {
        let url = format!("http://{}", listener.local_addr().unwrap());
        let (sent, requests) = mpsc::channel();
        let creations = Arc::new(AtomicUsize::new(0));
        let created = creations.clone();
        let thread = thread::spawn(move || {
            let mut stored_run = None;
            let mut lost_begin = None;
            for response in responses {
                let (mut socket, _) = listener.accept().unwrap();
                let request = read_request(&mut socket);
                let response = match response {
                    Response::LostBegin(id) => {
                        assert_eq!(request.path, "/v1/run.begin");
                        created.fetch_add(1, Ordering::Relaxed);
                        lost_begin = Some((
                            id,
                            request.headers["idempotency-key"].clone(),
                            request.body.clone(),
                        ));
                        Response::Disconnect
                    }
                    Response::ReplayBegin => {
                        let (id, key, body) = lost_begin.take().expect("lost begin");
                        assert_eq!(request.path, "/v1/run.begin");
                        begin(if request.headers["idempotency-key"] == key {
                            assert_eq!(request.body, body);
                            &id
                        } else {
                            created.fetch_add(1, Ordering::Relaxed);
                            "duplicate-run"
                        })
                    }
                    Response::StoreRun(id) => {
                        assert_eq!(request.path, "/v1/run.begin");
                        stored_run = Some((id.clone(), request.body.clone()));
                        begin(&id)
                    }
                    Response::CancelStoredRun => {
                        let (id, identity) = stored_run.take().expect("active run");
                        assert_eq!(request.path, "/v1/run.complete");
                        assert_eq!(request.body["run_id"], id);
                        assert_eq!(request.body["status"], "cancelled");
                        for field in ["org", "namespace", "user_id", "session_id"] {
                            assert_eq!(request.body[field], identity[field]);
                        }
                        completed(&id, "cancelled")
                    }
                    response => response,
                };
                sent.send(request).unwrap();
                let (status, body, content_type, hold) = match response {
                    Response::Json(body) => (200, body.to_string(), "application/json", None),
                    Response::Refusal(status, body) => {
                        (status, body.to_string(), "application/json", None)
                    }
                    Response::Hold(body, hold) => {
                        (200, body.to_string(), "application/json", Some(hold))
                    }
                    Response::Stream(body) => (200, body, "text/event-stream", None),
                    Response::Disconnect => continue,
                    Response::StoreRun(_)
                    | Response::CancelStoredRun
                    | Response::LostBegin(_)
                    | Response::ReplayBegin => unreachable!(),
                };
                write!(
                    socket,
                    "HTTP/1.1 {status} Test\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nX-Request-Id: echoed\r\nConnection: close\r\n\r\n",
                    body.len()
                )
                .unwrap();
                if let Some(hold) = hold {
                    hold.recv_timeout(WAIT).unwrap();
                }
                socket.write_all(body.as_bytes()).unwrap();
            }
            assert!(stored_run.is_none(), "run was not cancelled");
        });
        Self {
            url,
            requests,
            thread,
            creations,
        }
    }

    fn client(&self) -> Client {
        Client::builder("org", "ns", "bot")
            .base_url(&self.url)
            .api_key("token")
            .user_id("base-user")
            .session_id("base-session")
            .run_id("legacy-run")
            .timeout(WAIT)
            .retry(RetryPolicy::disabled())
            .build()
            .unwrap()
    }

    fn request(&self, path: &str) -> Request {
        let request = self.requests.recv_timeout(WAIT).unwrap();
        assert_eq!(request.path, path);
        request
    }

    fn finish(self) {
        self.thread.join().unwrap();
    }
}

fn begin(id: &str) -> Response {
    Response::Json(json!({"run_id": id, "started_at": "started"}))
}

fn completed(id: &str, status: &str) -> Response {
    Response::Json(json!({
        "run_id": id, "status": status, "duration_ms": 7, "used_applied": 2,
        "undelivered": 9
    }))
}

fn assert_busy(run: &mut RunHandle) {
    assert!(matches!(
        run.complete("done"),
        Err(RunFinishError::Busy { .. })
    ));
    assert_eq!(run.state(), RunState::Active);
}

#[test]
fn blank_base_scope_preserves_explicit_begin_scope_for_all_lifecycle_calls() {
    let server = Server::new(vec![
        begin("run"),
        Response::Json(json!({})),
        completed("run", "completed"),
    ]);
    let root = Client::builder("", "", "bot")
        .base_url(&server.url)
        .api_key("token")
        .build()
        .unwrap();
    let mut run = root
        .start_run_with_options(
            RunBeginInput::new("task")
                .org("target-org")
                .namespace("target-ns"),
            CallOptions::default(),
        )
        .unwrap();
    let started = server.request("/v1/run.begin");
    assert_eq!(started.body["org"], "target-org");
    assert_eq!(started.body["namespace"], "target-ns");
    let _: Value = run
        .client()
        .call(
            "memory.set",
            &json!({"value":"text"}),
            CallOptions::default(),
        )
        .unwrap()
        .data;
    let write = server.request("/v1/memory.set");
    assert_eq!(write.body["org"], "target-org");
    assert_eq!(write.body["namespace"], "target-ns");
    run.complete("done").unwrap();
    let finished = server.request("/v1/run.complete");
    assert_eq!(finished.body["org"], "target-org");
    assert_eq!(finished.body["namespace"], "target-ns");
    server.finish();
}

#[test]
fn nested_begin_is_parent_work_and_closed_clones_cannot_start_again() {
    let (release, wait) = mpsc::channel();
    let server = Server::new(vec![
        begin("parent"),
        Response::Hold(json!({"run_id":"child","started_at":"started"}), wait),
        completed("parent", "completed"),
    ]);
    let mut parent = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    let clone = parent.client().clone();
    let nested = thread::spawn(move || clone.start_run("child"));
    server.request("/v1/run.begin");
    assert_busy(&mut parent);
    release.send(()).unwrap();
    drop(nested.join().unwrap().unwrap());
    let clone = parent.client().clone();
    parent.complete("done").unwrap();
    server.request("/v1/run.complete");
    let error = clone
        .start_run_with_options(
            RunBeginInput::new("after close"),
            CallOptions::default()
                .idempotency_key("recovery-key")
                .request_id("recovery-rid"),
        )
        .unwrap_err();
    assert!(matches!(error.failure.error, Error::Input(_)));
    assert_eq!(error.call.idempotency_key.as_deref(), Some("recovery-key"));
    assert_eq!(error.call.request_id.as_deref(), Some("recovery-rid"));
    assert!(error.started.is_none());
    assert!(server.requests.try_recv().is_err());
    server.finish();
}

#[test]
fn per_job_binding_preserves_identity_and_does_not_mutate_base_or_other_runs() {
    let server = Server::new(vec![
        begin("first"),
        begin("second"),
        Response::Json(json!({"version": 1})),
        Response::Json(json!({"version": 1})),
        Response::Json(json!({"version": 1})),
        Response::Json(json!({"ok": true})),
        completed("first", "completed"),
        completed("second", "cancelled"),
    ]);
    let base = server.client();
    let mut first = base
        .start_run_with_options(
            RunBeginInput::new("task")
                .user_id("override-user")
                .session_id("override-session"),
            CallOptions::default().request_id("begin-id"),
        )
        .unwrap();
    let first_begin = server.request("/v1/run.begin");
    assert!(!first_begin.headers.contains_key("x-loom-run-id"));
    assert_eq!(first_begin.body["user_id"], "override-user");
    assert_eq!(first_begin.body["session_id"], "override-session");
    assert_eq!(first.started().metadata.request_id, "echoed");
    let mut second = base.start_run("another task").unwrap();
    server.request("/v1/run.begin");
    let derived = first.client().with_retry(RetryPolicy::disabled()).unwrap();
    derived
        .memory_set(MemorySetInput::new("key", "fact"))
        .unwrap();
    let write = server.request("/v1/memory.set");
    assert_eq!(write.headers["x-loom-run-id"], "first");
    assert_eq!(write.headers["authorization"], "Bearer token");
    assert_eq!(write.body["run_id"], "first");
    assert_eq!(write.body["user_id"], "override-user");
    assert_eq!(write.body["session_id"], "override-session");
    second
        .client()
        .memory_set(MemorySetInput::new("key", "fact"))
        .unwrap();
    let write = server.request("/v1/memory.set");
    assert_eq!(write.headers["x-loom-run-id"], "second");
    assert_eq!(write.body["session_id"], "base-session");
    base.memory_set(MemorySetInput::new("key", "fact")).unwrap();
    let write = server.request("/v1/memory.set");
    assert_eq!(write.headers["x-loom-run-id"], "legacy-run");
    assert_eq!(write.body["user_id"], "base-user");
    let route: Value = derived
        .request_json(RouteRequest::get("/v1/whoami"))
        .unwrap();
    assert_eq!(route["ok"], true);
    assert_eq!(
        server.request("/v1/whoami").headers["x-loom-run-id"],
        "first"
    );
    first.complete("done").unwrap();
    let finish = server.request("/v1/run.complete");
    assert!(!finish.headers.contains_key("x-loom-run-id"));
    assert_eq!(finish.body["user_id"], "override-user");
    assert_eq!(finish.body["session_id"], "override-session");
    second.cancel().unwrap();
    assert_eq!(
        server.request("/v1/run.complete").body["status"],
        "cancelled"
    );
    server.finish();
}

#[test]
fn default_completion_duration_is_left_to_the_server() {
    for status in ["completed", "failed", "cancelled"] {
        let server = Server::new(vec![begin("run"), completed("run", status)]);
        let mut run = server.client().start_run("task").unwrap();
        server.request("/v1/run.begin");
        let done = match status {
            "completed" => run.complete("done"),
            "failed" => run.fail(),
            _ => run.cancel(),
        }
        .unwrap();
        assert!(server
            .request("/v1/run.complete")
            .body
            .get("duration_ms")
            .is_none());
        assert_eq!(done.result.data.duration_ms, 7.into());
        server.finish();
    }
}

#[test]
fn duration_overflow_is_refused_before_completion_and_maximum_is_accepted() {
    let server = Server::new(vec![begin("run"), completed("run", "completed")]);
    let mut run = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    for value in ["18446744073709551616", "184467440737095516160"] {
        let duration: clickhouse_loom::Integer = serde_json::from_str(value).unwrap();
        assert!(matches!(
            run.finish_with_options(
                RunFinishOptions::completed().duration_ms(duration),
                CallOptions::default(),
            ),
            Err(RunFinishError::Input { .. })
        ));
        assert_eq!(run.state(), RunState::Active);
        assert!(run.pending_completion().is_none());
        assert!(matches!(
            server.requests.try_recv(),
            Err(mpsc::TryRecvError::Empty)
        ));
    }
    run.finish_with_options(
        RunFinishOptions::completed().duration_ms(u64::MAX),
        CallOptions::default(),
    )
    .unwrap();
    assert_eq!(
        server.request("/v1/run.complete").body["duration_ms"],
        json!(u64::MAX)
    );
    server.finish();
}

#[test]
fn facade_preserves_accounting_advanced_options_metadata_and_local_recovery() {
    let server = Server::new(vec![begin("run"), completed("run", "completed")]);
    let mut run = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    run.used([" key ", "hidden", "key", ""]).unwrap();
    run.delivered(["key"]).unwrap();
    assert!(run.complete("x".repeat(8001)).is_err());
    assert_eq!(run.state(), RunState::Active);
    assert!(run
        .finish_with_options(
            RunFinishOptions::completed(),
            CallOptions::default().idempotency_key("not-supported")
        )
        .is_err());
    assert_eq!(run.state(), RunState::Active);
    let done = run
        .finish_with_options(
            RunFinishOptions::completed()
                .final_response("done")
                .confidence(0.8)
                .weight(3)
                .duration_ms(7)
                .metadata(HashMap::from([("quality".into(), json!("checked"))]))
                .retain(RunCompleteInputRetain::Keep),
            CallOptions::default().request_id("finish-id"),
        )
        .unwrap();
    assert_eq!(done.filtered_out, ["hidden"]);
    assert_eq!(done.result.metadata.request_id, "echoed");
    assert_eq!(done.result.metadata.sent_request_id, "finish-id");
    assert_eq!(done.result.data.undelivered, 9.into());
    let sent = server.request("/v1/run.complete");
    assert_eq!(sent.body["memories_used"], json!(["key"]));
    assert_eq!(sent.body["confidence"], 0.8);
    assert_eq!(sent.body["weight"], 3);
    assert_eq!(sent.body["duration_ms"], 7);
    assert_eq!(sent.body["metadata"], json!({"quality": "checked"}));
    assert_eq!(sent.body["retain"], "keep");
    assert_eq!(sent.body["outcome"], "positive");
    assert_eq!(run.state(), RunState::Closed);
    assert_eq!(run.completion().unwrap().filtered_out, ["hidden"]);
    assert!(run.pending_completion().is_none());
    assert!(run.fail().is_err());
    assert!(run
        .client()
        .memory_set(MemorySetInput::new("key", "fact"))
        .is_err());
    assert!(run.used(["late"]).is_err());
    let debug = format!("{run:?} {:?} {done:?}", run.client());
    for secret in ["hidden", "finish-id", "token", "checked", "done"] {
        assert!(!debug.contains(secret));
    }
    server.finish();
}

#[test]
fn slow_response_body_keeps_completion_busy_until_job_and_decode_finish() {
    let (release, hold) = mpsc::channel();
    let server = Server::new(vec![
        begin("run"),
        Response::Hold(json!({"version": 1}), hold),
        completed("run", "completed"),
    ]);
    let mut run = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    let bound = run.client().clone();
    let task = thread::spawn(move || bound.memory_set(MemorySetInput::new("key", "fact")));
    server.request("/v1/memory.set");
    assert_busy(&mut run);
    release.send(()).unwrap();
    task.join().unwrap().unwrap();
    run.complete("done").unwrap();
    server.request("/v1/run.complete");
    server.finish();
}

#[test]
fn terminal_stream_event_releases_async_owner_without_another_next() {
    let events = concat!(
        "data: {\"object\":\"chat.completion.chunk\",\"id\":\"assistant-run\",\"choices\":[{\"delta\":{\"content\":\"answer\"}}]}\n\n",
        "data: [DONE]\n\n"
    );
    let server = Server::new(vec![
        begin("run"),
        Response::Stream(events.into()),
        completed("run", "completed"),
    ]);
    let mut run = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    let mut stream = run.client().assistant().stream("question").unwrap();
    let sent = server.request("/v1/assistant/chat/completions");
    assert_eq!(sent.headers["x-loom-run-id"], "run");
    assert_busy(&mut run);
    assert_eq!(
        stream.next().unwrap().unwrap(),
        AssistantEvent::Text("answer".into())
    );
    assert_busy(&mut run);
    let AssistantEvent::Answer(answer) = stream.next().unwrap().unwrap() else {
        panic!("expected terminal answer");
    };
    assert_eq!(answer.run_id, "assistant-run");
    run.complete("done").unwrap();
    assert!(stream.next().is_none());
    server.request("/v1/run.complete");
    server.finish();
}

#[test]
fn disconnected_completion_is_unknown_and_is_not_repeated() {
    let server = Server::new(vec![begin("run"), Response::Disconnect]);
    let mut run = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    assert!(matches!(
        run.complete("done"),
        Err(RunFinishError::Call { .. })
    ));
    server.request("/v1/run.complete");
    assert_eq!(run.state(), RunState::CompletionUnknown);
    assert_eq!(
        run.pending_completion().unwrap().final_response.as_deref(),
        Some("done")
    );
    assert!(run.complete("retry").is_err());
    assert!(run.completion().is_none());
    server.finish();
}

#[test]
fn completion_connect_refusal_allows_corrected_completion() {
    let server = Server::new(vec![begin("run")]);
    let address = server.url.trim_start_matches("http://").to_owned();
    let mut run = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    server.finish();
    assert!(matches!(
        run.complete("first"),
        Err(RunFinishError::Call { failure, .. })
            if matches!(&failure.error, Error::Transport(error) if error.is_connect())
    ));
    assert_eq!(run.state(), RunState::Active);
    let server = Server::with_listener(
        TcpListener::bind(address).unwrap(),
        vec![completed("run", "completed")],
    );
    run.complete("corrected").unwrap();
    assert_eq!(
        server.request("/v1/run.complete").body["final_response"],
        "corrected"
    );
    server.finish();
}

#[test]
fn completion_admission_refusal_allows_corrected_completion() {
    for (status, code) in [
        (400, "IDENTITY_INCOMPLETE"),
        (429, "RATE_LIMITED"),
        (403, "AUTH_INSUFFICIENT"),
        (403, "POLICY_FORBIDDEN"),
    ] {
        let server = Server::new(vec![
            begin("run"),
            Response::Refusal(status, json!({"detail":{"code":code}})),
            completed("run", "completed"),
        ]);
        let client = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("token")
            .pacing(false)
            .build()
            .unwrap();
        let mut run = client.start_run("task").unwrap();
        server.request("/v1/run.begin");
        let error = run.complete("first").unwrap_err();
        server.request("/v1/run.complete");
        assert_eq!(run.state(), RunState::Active, "{error:?}");
        assert!(run.pending_completion().is_none());
        run.complete("corrected").unwrap();
        assert_eq!(
            server.request("/v1/run.complete").body["final_response"],
            "corrected"
        );
        server.finish();
    }
}

#[test]
fn unrecognized_completion_refusals_remain_unknown() {
    for (status, code) in [
        (400, "INVALID_INPUT"),
        (403, "FORBIDDEN"),
        (403, "IDENTITY_INCOMPLETE"),
        (500, "IDENTITY_INCOMPLETE"),
    ] {
        let server = Server::new(vec![
            begin("run"),
            Response::Refusal(status, json!({"detail":{"code":code}})),
        ]);
        let mut run = server.client().start_run("task").unwrap();
        server.request("/v1/run.begin");
        assert!(run.complete("first").is_err());
        server.request("/v1/run.complete");
        assert_eq!(run.state(), RunState::CompletionUnknown);
        assert_eq!(
            run.pending_completion().unwrap().final_response.as_deref(),
            Some("first")
        );
        assert!(run.complete("again").is_err());
        server.finish();
    }
}

#[test]
fn runtime_refusal_keeps_run_active_and_failure_has_failed_status() {
    let server = Server::new(vec![begin("run"), completed("run", "failed")]);
    let mut run = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    let runtime = tokio::runtime::Builder::new_current_thread()
        .build()
        .unwrap();
    runtime.block_on(async {
        assert!(matches!(
            run.complete("done"),
            Err(RunFinishError::Input {
                error: Error::Configuration(_)
            })
        ));
        assert_eq!(run.state(), RunState::Active);
        let error = run
            .client()
            .start_run_with_options(
                RunBeginInput::new("nested"),
                CallOptions::default()
                    .idempotency_key("recovery-key")
                    .request_id("recovery-rid"),
            )
            .unwrap_err();
        assert!(matches!(error.failure.error, Error::Configuration(_)));
        assert_eq!(error.call.idempotency_key.as_deref(), Some("recovery-key"));
        assert_eq!(error.call.request_id.as_deref(), Some("recovery-rid"));
        assert!(error.started.is_none());
        assert!(server.requests.try_recv().is_err());
    });
    run.fail().unwrap();
    let finish = server.request("/v1/run.complete");
    assert_eq!(finish.body["status"], "failed");
    assert_eq!(finish.body["outcome"], "negative");
    assert_eq!(
        run.completion().unwrap().result.data.status,
        clickhouse_loom::RunCompleteOutputStatus::Failed
    );
    server.finish();
}

#[test]
fn dropping_owner_disables_bound_clones_without_sending_completion() {
    let server = Server::new(vec![begin("run"), Response::Json(json!({"version": 1}))]);
    let base = server.client();
    let run = base.start_run("task").unwrap();
    server.request("/v1/run.begin");
    let bound = run.client().clone();
    drop(run);
    assert!(bound
        .memory_set(MemorySetInput::new("key", "fact"))
        .is_err());
    base.memory_set(MemorySetInput::new("key", "fact")).unwrap();
    server.request("/v1/memory.set");
    server.finish();
}

#[test]
fn explicit_reliance_override_recovers_from_payload_limit() {
    let server = Server::new(vec![begin("run"), completed("run", "completed")]);
    let mut run = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    run.used((0..501).map(|n| format!("key-{n}"))).unwrap();
    assert!(run.complete("done").is_err());
    assert_eq!(run.state(), RunState::Active);
    run.finish_with_options(
        RunFinishOptions::completed().memories_used(["selected"]),
        CallOptions::default(),
    )
    .unwrap();
    assert_eq!(
        server.request("/v1/run.complete").body["memories_used"],
        json!(["selected"])
    );
    server.finish();
}

#[test]
fn typed_generic_historical_and_raw_asks_require_explicit_reliance() {
    let answer = |key: &str| {
        Response::Json(json!({
            "answer": "answer", "source": "synthesized", "abstain": false,
            "memory_keys": [key],
            "results": [{
                "memory_key":key,"namespace":"ns","source":"fact",
                "memory_type":"semantic","content_excerpt":"evidence","distance":0.1,"similarity":0.9
            }]
        }))
    };
    let server = Server::new(vec![
        begin("run"),
        answer("typed"),
        answer("generic"),
        answer("historical"),
        answer("raw"),
        completed("run", "completed"),
    ]);
    let mut run = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    run.delivered(std::iter::empty::<&str>()).unwrap();
    run.client()
        .memory_ask(clickhouse_loom::MemoryAskInput::new("question"))
        .unwrap();
    let typed = server.request("/v1/memory.ask");
    assert_eq!(typed.headers["x-loom-run-id"], "run");
    assert!(typed.body.get("run_id").is_none());
    run.client()
        .call::<Value>(
            "memory.ask",
            &json!({"query": "question", "run_id": "explicit-filter"}),
            CallOptions::default(),
        )
        .unwrap();
    assert_eq!(
        server.request("/v1/memory.ask").body["run_id"],
        "explicit-filter"
    );
    run.client()
        .call::<Value>(
            "memory.ask",
            &json!({"query": "question", "version": 1}),
            CallOptions::default(),
        )
        .unwrap();
    server.request("/v1/memory.ask");
    let _: Value = run
        .client()
        .request_json(RouteRequest::post("/v1/memory.ask").json(&json!({"query": "question"})))
        .unwrap();
    assert_eq!(
        server.request("/v1/memory.ask").headers["x-loom-run-id"],
        "run"
    );
    run.complete("done").unwrap();
    assert_eq!(
        server.request("/v1/run.complete").body["memories_used"],
        json!([])
    );
    server.finish();
}

#[test]
fn asks_require_explicit_reliance_even_with_citations_and_reinforcement_disabled() {
    for (explicit, override_keys) in [(false, false), (true, false), (false, true)] {
        let server = Server::new(vec![
            begin("run"),
            Response::Json(json!({
                "answer":"Use [shared]","source":"synthesized","abstain":false,
                "memory_keys":["shared"],
                "results":[{
                    "memory_key":"shared","namespace":"ns","source":"fact",
                    "user_id":"user-a","session_id":"session-a","agent":"other",
                    "memory_type":"semantic","content_excerpt":"evidence","distance":0.1,"similarity":0.9
                }]
            })),
            completed("run", "completed"),
        ]);
        let mut run = server
            .client()
            .start_run_with_options(
                RunBeginInput::new("task")
                    .user_id("user-a")
                    .session_id("session-a"),
                CallOptions::default(),
            )
            .unwrap();
        server.request("/v1/run.begin");
        run.client()
            .memory_ask(
                clickhouse_loom::MemoryAskInput::new("question")
                    .read_scope(clickhouse_loom::MemoryAskInputReadScope::OwnUser)
                    .reinforce(false),
            )
            .unwrap();
        server.request("/v1/memory.ask");
        if explicit {
            run.used(["shared"]).unwrap();
        }
        let mut options = RunFinishOptions::completed();
        if override_keys {
            options = options.memories_used(["shared"]);
        }
        run.finish_with_options(options, CallOptions::default())
            .unwrap();
        let done = server.request("/v1/run.complete");
        assert_eq!(
            done.body["memories_used"],
            if explicit || override_keys {
                json!(["shared"])
            } else {
                json!([])
            }
        );
        server.finish();
    }
}

#[test]
fn caller_run_id_is_normalized_and_matches_bound_attribution() {
    let server = Server::new(vec![
        begin("run"),
        Response::Json(json!({"version":1})),
        completed("run", "completed"),
    ]);
    let mut run = server
        .client()
        .start_run_with_options(
            RunBeginInput::new("task").run_id("\t run \n"),
            CallOptions::default(),
        )
        .unwrap();
    assert_eq!(server.request("/v1/run.begin").body["run_id"], "run");
    run.client()
        .memory_set(MemorySetInput::new("key", "value"))
        .unwrap();
    let request = server.request("/v1/memory.set");
    assert_eq!(request.body["run_id"], request.headers["x-loom-run-id"]);
    assert_eq!(request.body["run_id"], "run");
    run.cancel().unwrap();
    assert_eq!(server.request("/v1/run.complete").body["run_id"], "run");
    server.finish();
}

#[test]
fn rejected_returned_ids_preserve_begin_response_for_explicit_recovery() {
    for id in ["tâche", " run ", "-", "", "run\nbad", &"x".repeat(129)] {
        let server = Server::new(vec![begin(id)]);
        let error = server
            .client()
            .start_run_with_options(
                RunBeginInput::new("private-goal").run_id("requested"),
                CallOptions::default()
                    .idempotency_key("recovery-key")
                    .request_id("recovery-rid"),
            )
            .unwrap_err();
        assert_eq!(
            server.request("/v1/run.begin").headers["idempotency-key"],
            "recovery-key"
        );
        assert_eq!(error.call.idempotency_key.as_deref(), Some("recovery-key"));
        assert_eq!(error.call.request_id.as_deref(), Some("recovery-rid"));
        assert_eq!(error.requested_run_id, "requested");
        assert_eq!(error.started.as_ref().unwrap().data.run_id, id);
        assert_eq!(
            error.started.as_ref().unwrap().metadata.request_id,
            "echoed"
        );
        assert_eq!(
            error.failure.metadata.as_ref().unwrap().request_id,
            "echoed"
        );
        assert_eq!(
            error.failure.error.category(),
            clickhouse_loom::ErrorCategory::Internal
        );
        assert!(!error.failure.error.retryable());
        assert!(error.to_string().contains("returned an unusable ID"));
        assert!(!format!("{error:?}").contains("private-goal"));
        for text in [format!("{error:?}"), error.to_string()] {
            assert!(!text.contains("recovery-key"));
            assert!(!text.contains("recovery-rid"));
        }
        assert!(server.requests.try_recv().is_err());
        server.finish();
    }
    let server = Server::new(vec![
        Response::StoreRun("tâche".into()),
        Response::CancelStoredRun,
    ]);
    let client = server.client();
    let error = client
        .start_run_with_options(
            RunBeginInput::new("task")
                .run_id("requested")
                .user_id("run-user")
                .session_id("run-session"),
            CallOptions::default(),
        )
        .unwrap_err();
    server.request("/v1/run.begin");
    client
        .run_complete(
            clickhouse_loom::RunCompleteInput::new(
                &error.started.as_ref().unwrap().data.run_id,
                clickhouse_loom::RunCompleteInputStatus::Cancelled,
            )
            .user_id(error.input.user_id.as_ref().unwrap())
            .session_id(error.input.session_id.as_ref().unwrap()),
        )
        .unwrap();
    let done = server.request("/v1/run.complete");
    assert_eq!(done.body["run_id"], "tâche");
    assert_eq!(done.body["user_id"], "run-user");
    assert_eq!(done.body["session_id"], "run-session");
    server.finish();

    let server = Server::new(vec![Response::Json(json!({"run_id":7}))]);
    let error = server
        .client()
        .start_run_with_options(
            RunBeginInput::new("task"),
            CallOptions::default()
                .idempotency_key("recovery-key")
                .request_id("recovery-rid"),
        )
        .unwrap_err();
    assert_eq!(
        server.request("/v1/run.begin").headers["idempotency-key"],
        "recovery-key"
    );
    assert_eq!(error.call.idempotency_key.as_deref(), Some("recovery-key"));
    assert_eq!(error.call.request_id.as_deref(), Some("recovery-rid"));
    assert!(error.started.is_none());
    assert!(matches!(error.failure.error, Error::Protocol { .. }));
    assert_eq!(
        error.failure.metadata.as_ref().unwrap().request_id,
        "echoed"
    );
    server.finish();
}

#[test]
fn non_ascii_run_id_is_refused_before_begin() {
    let server = Server::new(vec![]);
    let error = server
        .client()
        .start_run_with_options(
            RunBeginInput::new("goal").run_id("tâche"),
            CallOptions::default().idempotency_key("recovery-key"),
        )
        .unwrap_err();
    assert!(matches!(error.failure.error, Error::Input(_)));
    assert_eq!(error.requested_run_id, "tâche");
    assert_eq!(error.call.idempotency_key.as_deref(), Some("recovery-key"));
    assert!(error.started.is_none());
    assert!(server.requests.try_recv().is_err());
    server.finish();
}

#[test]
fn lost_replacement_begin_reuses_the_original_replay_key() {
    for explicit in [false, true] {
        let server = Server::new(vec![
            Response::LostBegin("replacement-run".into()),
            Response::ReplayBegin,
        ]);
        let client = server.client();
        let mut options = CallOptions::default()
            .timeout(Duration::from_secs(3))
            .retry(RetryPolicy::disabled())
            .request_id("recovery-rid");
        if explicit {
            options = options.idempotency_key("recovery-key");
        }
        let error = client
            .start_run_with_options(RunBeginInput::new("goal").run_id("occupied-run"), options)
            .unwrap_err();
        let first = server.request("/v1/run.begin");
        assert_eq!(error.call.timeout, Some(Duration::from_secs(3)));
        assert_eq!(error.call.request_id.as_deref(), Some("recovery-rid"));
        assert_eq!(error.call.retry.as_ref().unwrap().max_attempts, 1);
        assert_eq!(
            error.call.idempotency_key.as_deref(),
            Some(first.headers["idempotency-key"].as_str())
        );
        if explicit {
            assert_eq!(first.headers["idempotency-key"], "recovery-key");
            assert_eq!(error.call.idempotency_key.as_deref(), Some("recovery-key"));
        }
        for text in [format!("{error:?}"), error.to_string()] {
            assert!(!text.contains(&first.headers["idempotency-key"]));
            assert!(!text.contains("recovery-rid"));
        }
        let run = client
            .start_run_with_options(*error.input, *error.call)
            .unwrap();
        let replay = server.request("/v1/run.begin");
        assert_eq!(run.id(), "replacement-run");
        assert_eq!(run.started().data.started_at, "started");
        assert_eq!(first.body, replay.body);
        assert_eq!(
            first.headers["idempotency-key"],
            replay.headers["idempotency-key"]
        );
        assert_eq!(server.creations.load(Ordering::Relaxed), 1);
        server.finish();
    }
}

#[test]
fn locally_refused_begin_preserves_supplied_options_without_dispatch() {
    let server = Server::new(vec![]);
    let mut invalid_retry = RetryPolicy::disabled();
    invalid_retry.max_attempts = 0;
    let options = CallOptions::default()
        .idempotency_key("recovery-key")
        .request_id("recovery-rid");
    for call in [
        options.clone().idempotency_key(""),
        options.clone().idempotency_key("bad key"),
        options.clone().timeout(Duration::ZERO),
        options.clone().request_id("bad request"),
        options.clone().retry(invalid_retry),
    ] {
        let error = server
            .client()
            .start_run_with_options(RunBeginInput::new("goal").run_id("requested"), call.clone())
            .unwrap_err();
        if call.retry.is_some() {
            assert!(matches!(error.failure.error, Error::Configuration(_)));
        } else {
            assert!(matches!(error.failure.error, Error::Input(_)));
        }
        assert!(error.started.is_none());
        assert!(error.failure.metadata.is_none());
        assert_eq!(error.call.idempotency_key, call.idempotency_key);
        assert_eq!(error.call.request_id, call.request_id);
        assert_eq!(error.call.timeout, call.timeout);
        assert_eq!(
            error.call.retry.as_ref().map(|r| r.max_attempts),
            call.retry.as_ref().map(|r| r.max_attempts)
        );
        assert!(server.requests.try_recv().is_err());
    }
    server.finish();
}

#[test]
fn ask_evidence_never_bypasses_the_delivered_constraint() {
    let server = Server::new(vec![
        begin("run"),
        Response::Json(json!({
            "answer":"grounded","source":"synthesized","abstain":false,
            "memory_keys":["foreign","collision","local","turn:session:1"],
            "results":[
                {"memory_key":"foreign","namespace":"other","source":"fact"},
                {"memory_key":"collision","namespace":"other","source":"fact"},
                {"memory_key":"collision","namespace":"ns","source":"fact"},
                {"memory_key":"local","namespace":"ns","source":"fact"},
                {"memory_key":"turn:session:1","namespace":"ns","source":"evidence"}
            ]
        })),
        completed("run", "completed"),
    ]);
    let mut run = server.client().start_run("task").unwrap();
    server.request("/v1/run.begin");
    run.delivered([] as [&str; 0]).unwrap();
    run.client()
        .call::<Value>(
            "memory.ask",
            &json!({"query":"question","namespace_scope":"all_mine"}),
            CallOptions::default(),
        )
        .unwrap();
    server.request("/v1/memory.ask");
    run.used(["local"]).unwrap();
    let done = run.complete("done").unwrap();
    assert_eq!(done.filtered_out, ["local"]);
    assert_eq!(
        server.request("/v1/run.complete").body["memories_used"],
        json!([])
    );
    server.finish();
}
