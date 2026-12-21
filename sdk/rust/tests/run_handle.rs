use std::{
    collections::HashMap,
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        Arc,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

use clickhouse_loom::{
    CallOptions, CallResult, Client, CredentialFuture, CredentialProvider, Error, Integer,
    MemoryAskInput, MemorySetInput, RetryPolicy, RunBeginInput, RunCompleteInputOutcome,
    RunCompleteInputRetain, RunFinishError, RunFinishOptions, RunReflection, RunState,
};
use serde_json::{json, Value};
use tokio::sync::{mpsc, Mutex};

struct Request {
    path: String,
    headers: HashMap<String, String>,
    body: Value,
}

enum Reply {
    Json(u16, Value),
    Hold,
    Truncated(u16),
    Disconnect,
    StoreRun(String),
    CancelStoredRun,
    LostBegin(String),
    ReplayBegin,
}

struct Server {
    url: String,
    requests: Mutex<mpsc::UnboundedReceiver<Request>>,
    stop: Arc<AtomicBool>,
    worker: Option<JoinHandle<()>>,
    creations: Arc<AtomicUsize>,
}

impl Server {
    fn new(replies: Vec<Reply>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        Self::with_listener(listener, replies)
    }

    fn with_listener(listener: TcpListener, replies: Vec<Reply>) -> Self {
        listener.set_nonblocking(true).unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let (sender, receiver) = mpsc::unbounded_channel();
        let stop = Arc::new(AtomicBool::new(false));
        let stopped = stop.clone();
        let creations = Arc::new(AtomicUsize::new(0));
        let created = creations.clone();
        let worker = thread::spawn(move || {
            let mut held = Vec::new();
            let mut stored_run = None;
            let mut lost_begin = None;
            for reply in replies {
                let deadline = Instant::now() + Duration::from_secs(5);
                let mut socket = loop {
                    if stopped.load(Ordering::Relaxed) || Instant::now() >= deadline {
                        return;
                    }
                    match listener.accept() {
                        Ok((socket, _)) => break socket,
                        Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                            thread::park_timeout(Duration::from_millis(2));
                        }
                        Err(error) => panic!("accept failed: {error}"),
                    }
                };
                socket.set_nonblocking(false).unwrap();
                socket
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                socket
                    .set_write_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                let request = read_request(&mut socket);
                let reply = match reply {
                    Reply::LostBegin(id) => {
                        assert_eq!(request.path, "/v1/run.begin");
                        created.fetch_add(1, Ordering::Relaxed);
                        lost_begin = Some((
                            id,
                            request.headers["idempotency-key"].clone(),
                            request.body.clone(),
                        ));
                        Reply::Disconnect
                    }
                    Reply::ReplayBegin => {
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
                    Reply::StoreRun(id) => {
                        assert_eq!(request.path, "/v1/run.begin");
                        stored_run = Some((id.clone(), request.body.clone()));
                        begin(&id)
                    }
                    Reply::CancelStoredRun => {
                        let (id, identity) = stored_run.take().expect("active run");
                        assert_eq!(request.path, "/v1/run.complete");
                        assert_eq!(request.body["run_id"], id);
                        assert_eq!(request.body["status"], "cancelled");
                        for field in ["org", "namespace", "user_id", "session_id"] {
                            assert_eq!(request.body[field], identity[field]);
                        }
                        assert!(!request.headers.contains_key("x-loom-run-id"));
                        complete(&id, "cancelled")
                    }
                    reply => reply,
                };
                match reply {
                    Reply::Json(status, body) => {
                        let body = serde_json::to_vec(&body).unwrap();
                        let header = format!(
                            "HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\n\
                             Content-Length: {}\r\nConnection: close\r\n\
                             X-Request-Id: echoed\r\nX-Schema-Version: 7\r\n\r\n",
                            body.len()
                        );
                        let _ = socket.write_all(header.as_bytes());
                        let _ = socket.write_all(&body);
                    }
                    Reply::Hold => {
                        socket
                            .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n")
                            .unwrap();
                        held.push(socket);
                    }
                    Reply::Truncated(status) => {
                        write!(
                            socket,
                            "HTTP/1.1 {status} Test\r\nContent-Length: 100\r\n\r\n"
                        )
                        .unwrap();
                    }
                    Reply::Disconnect => drop(socket),
                    Reply::StoreRun(_)
                    | Reply::CancelStoredRun
                    | Reply::LostBegin(_)
                    | Reply::ReplayBegin => unreachable!(),
                }
                let _ = sender.send(request);
            }
            assert!(stored_run.is_none(), "run was not cancelled");
            while !held.is_empty() && !stopped.load(Ordering::Relaxed) {
                thread::park();
            }
        });
        Self {
            url,
            requests: Mutex::new(receiver),
            stop,
            worker: Some(worker),
            creations,
        }
    }

    fn client(&self) -> Client {
        Client::builder("org", "ns", "agent")
            .api_key("test-token")
            .base_url(&self.url)
            .build()
            .unwrap()
    }

    async fn request(&self) -> Request {
        tokio::time::timeout(Duration::from_secs(3), self.requests.lock().await.recv())
            .await
            .unwrap()
            .unwrap()
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(worker) = self.worker.take() {
            worker.thread().unpark();
            worker.join().unwrap();
        }
    }
}

fn read_request(socket: &mut TcpStream) -> Request {
    let mut reader = BufReader::new(socket);
    let mut line = String::new();
    reader.read_line(&mut line).unwrap();
    let path = line.split_whitespace().nth(1).unwrap().to_owned();
    let mut headers = HashMap::new();
    loop {
        line.clear();
        reader.read_line(&mut line).unwrap();
        if line == "\r\n" {
            break;
        }
        let (name, value) = line.split_once(':').unwrap();
        headers.insert(name.to_ascii_lowercase(), value.trim().to_owned());
    }
    let length = headers["content-length"].parse().unwrap();
    let mut body = vec![0; length];
    reader.read_exact(&mut body).unwrap();
    Request {
        path,
        headers,
        body: serde_json::from_slice(&body).unwrap(),
    }
}

fn begin(id: &str) -> Reply {
    Reply::Json(
        200,
        json!({"run_id":id, "started_at":"start", "status":"active"}),
    )
}

fn complete(id: &str, status: &str) -> Reply {
    Reply::Json(
        200,
        json!({
            "run_id":id, "status":status, "duration_ms":12, "used_applied":2,
            "undelivered":9, "memories_written":["private-written"]
        }),
    )
}

fn answer(source: &str, abstain: bool, keys: Value) -> Reply {
    let results: Vec<Value> = keys
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .map(|key| json!({
            "memory_key":key.trim(),"namespace":"ns","source":"fact",
            "memory_type":"semantic","content_excerpt":"evidence","distance":0.1,"similarity":0.9
        }))
        .collect();
    Reply::Json(
        200,
        json!({"answer":"grounded", "source":source, "abstain":abstain, "memory_keys":keys,"results":results}),
    )
}

#[tokio::test]
async fn asks_never_infer_completion_reliance_from_keys_or_citations() {
    for (text, reinforce, own_user) in [
        ("No citations", true, false),
        ("Use [shared]", true, false),
        ("Use [shared]", true, true),
        ("Use [shared]", false, true),
    ] {
        let mut response = match answer("synthesized", false, json!(["shared"])) {
            Reply::Json(_, response) => response,
            _ => unreachable!(),
        };
        response["answer"] = json!(text);
        response["results"][0]["user_id"] = json!("user-a");
        response["results"][0]["session_id"] = json!("session-a");
        response["results"][0]["agent"] = json!("other-agent");
        let server = Server::new(vec![
            begin("run"),
            Reply::Json(200, response),
            complete("run", "completed"),
        ]);
        let mut run = server
            .client()
            .start_run_with_options(
                RunBeginInput::new("goal")
                    .user_id("user-a")
                    .session_id("session-a"),
                CallOptions::default(),
            )
            .await
            .unwrap();
        server.request().await;
        run.client()
            .memory_ask(
                MemoryAskInput::new("question")
                    .reinforce(reinforce)
                    .read_scope(if own_user {
                        clickhouse_loom::MemoryAskInputReadScope::OwnUser
                    } else {
                        clickhouse_loom::MemoryAskInputReadScope::Namespace
                    })
                    .user_id("user-a"),
            )
            .await
            .unwrap();
        server.request().await;
        run.complete(text).await.unwrap();
        let finished = server.request().await;
        assert_eq!(finished.body["memories_used"], json!([]), "{text}");
        assert!(finished.body.get("outcome").is_none());
    }
}

#[tokio::test]
async fn evaluation_asks_preserve_explicit_used_reports_and_completion_overrides() {
    for override_keys in [false, true] {
        let server = Server::new(vec![
            begin("run"),
            answer("synthesized", false, json!(["pool"])),
            complete("run", "completed"),
        ]);
        let mut run = server.client().start_run("goal").await.unwrap();
        server.request().await;
        run.client()
            .memory_ask(MemoryAskInput::new("question").reinforce(false))
            .await
            .unwrap();
        server.request().await;
        run.used(["reported"]).unwrap();
        let mut options = RunFinishOptions::completed();
        if override_keys {
            options = options.memories_used(["override"]);
        }
        run.finish_with_options(options, CallOptions::default())
            .await
            .unwrap();
        let finished = server.request().await;
        assert_eq!(
            finished.body["memories_used"],
            if override_keys {
                json!(["override"])
            } else {
                json!(["reported"])
            }
        );
    }
}

#[tokio::test]
async fn rejected_begin_response_allows_explicit_cancellation_of_the_stored_run() {
    let server = Server::new(vec![
        Reply::StoreRun("tâche".into()),
        Reply::CancelStoredRun,
    ]);
    let client = server.client();
    let error = client
        .start_run_with_options(
            RunBeginInput::new("goal")
                .run_id("requested")
                .user_id("run-user")
                .session_id("run-session"),
            CallOptions::default(),
        )
        .await
        .unwrap_err();
    server.request().await;
    let actual_id = &error.started.as_ref().unwrap().data.run_id;
    let result = client
        .run_complete(
            clickhouse_loom::RunCompleteInput::new(
                actual_id,
                clickhouse_loom::RunCompleteInputStatus::Cancelled,
            )
            .org(error.input.org.as_ref().unwrap())
            .namespace(error.input.namespace.as_ref().unwrap())
            .user_id(error.input.user_id.as_ref().unwrap())
            .session_id(error.input.session_id.as_ref().unwrap()),
        )
        .await
        .unwrap();
    assert_eq!(result.run_id, "tâche");
    server.request().await;
}

#[tokio::test]
async fn malformed_returned_run_ids_preserve_response_and_failure_metadata() {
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
            .await
            .unwrap_err();
        assert_eq!(
            server.request().await.headers["idempotency-key"],
            "recovery-key"
        );
        assert_eq!(error.call.idempotency_key.as_deref(), Some("recovery-key"));
        assert_eq!(error.call.request_id.as_deref(), Some("recovery-rid"));
        assert_eq!(error.requested_run_id, "requested");
        assert_eq!(error.input.run_id.as_deref(), Some("requested"));
        let started = error.started.as_ref().unwrap();
        assert_eq!(started.data.run_id, id);
        assert_eq!(started.data.started_at, "start");
        assert_eq!(started.metadata.request_id, "echoed");
        assert_eq!(started.metadata.schema_version.as_deref(), Some("7"));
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
        assert!(server.requests.lock().await.try_recv().is_err());
    }
}

#[tokio::test]
async fn invalid_begin_json_does_not_fabricate_a_started_response() {
    let server = Server::new(vec![Reply::Json(200, json!({"run_id":7}))]);
    let error = server
        .client()
        .start_run_with_options(
            RunBeginInput::new("goal"),
            CallOptions::default()
                .idempotency_key("recovery-key")
                .request_id("recovery-rid"),
        )
        .await
        .unwrap_err();
    assert_eq!(
        server.request().await.headers["idempotency-key"],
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
}

#[tokio::test]
async fn caller_run_id_is_normalized_before_begin_and_bound_calls() {
    let server = Server::new(vec![
        begin("run"),
        Reply::Json(200, json!({"version":1})),
        complete("run", "completed"),
    ]);
    let mut run = server
        .client()
        .start_run_with_options(
            RunBeginInput::new("goal").run_id("\t run \n"),
            CallOptions::default(),
        )
        .await
        .unwrap();
    assert_eq!(server.request().await.body["run_id"], "run");
    run.client()
        .memory_set(MemorySetInput::new("key", "value"))
        .await
        .unwrap();
    let written = server.request().await;
    assert_eq!(written.body["run_id"], written.headers["x-loom-run-id"]);
    assert_eq!(written.body["run_id"], "run");
    run.complete("done").await.unwrap();
    assert_eq!(server.request().await.body["run_id"], "run");
}

#[tokio::test]
async fn ask_evidence_never_bypasses_the_delivered_constraint() {
    for scope in [json!({}), json!({"namespace_scope":"all_mine"})] {
        let mut replies = vec![
            begin("run"),
            Reply::Json(
                200,
                json!({
                    "answer":"grounded","source":"synthesized","abstain":false,
                "memory_keys":["foreign","collision","local","implicit","chunk:1","missing","record","turn:session:1"],
                    "results":[
                        {"memory_key":"foreign","namespace":"other","source":"fact"},
                        {"memory_key":"collision","namespace":"other","source":"fact"},
                        {"memory_key":"collision","namespace":"ns","source":"fact"},
                        {"memory_key":"local","namespace":"ns","source":"fact"},
                        {"memory_key":"implicit","source":"fact"},
                        {"memory_key":"chunk:1","namespace":"ns","source":"chunk","parent_memory_key":"parent"},
                    {"memory_key":"record","namespace":"ns","source":"record"},
                    {"memory_key":"turn:session:1","namespace":"ns","source":"evidence"}
                    ]
                }),
            ),
            Reply::Json(
                200,
                json!({
                    "answer":"precedent","source":"precedent","abstain":false,
                    "memory_keys":["unresolved-precedent"],"results":[]
                }),
            ),
            complete("run", "completed"),
        ];
        if let Reply::Json(_, body) = &mut replies[1] {
            for hit in body["results"].as_array_mut().unwrap() {
                hit["memory_type"] = json!("semantic");
                hit["content_excerpt"] = json!("evidence");
                hit["distance"] = json!(0.1);
                hit["similarity"] = json!(0.9);
            }
        }
        let server = Server::new(replies);
        let mut run = server.client().start_run("goal").await.unwrap();
        server.request().await;
        run.delivered([] as [&str; 0]).unwrap();
        let mut input = scope;
        input["query"] = json!("question");
        if input.get("namespace_scope").is_some() {
            run.client()
                .memory_ask(
                    MemoryAskInput::new("question")
                        .namespace_scope(clickhouse_loom::MemoryAskInputNamespaceScope::AllMine),
                )
                .await
                .unwrap();
        } else {
            let _: CallResult<Value> = run
                .client()
                .call("memory.ask", &input, CallOptions::default())
                .await
                .unwrap();
        }
        server.request().await;
        let _: CallResult<Value> = run
            .client()
            .call("memory.ask", &input, CallOptions::default())
            .await
            .unwrap();
        server.request().await;
        run.used(["local", "implicit", "parent"]).unwrap();
        let done = run.complete("done").await.unwrap();
        assert_eq!(done.filtered_out, ["local", "implicit", "parent"]);
        assert_eq!(server.request().await.body["memories_used"], json!([]));
    }
}

#[tokio::test]
async fn non_ascii_run_id_is_refused_before_begin() {
    for id in ["tâche", "run\nbad", "run\u{007f}", &"x".repeat(129)] {
        let server = Server::new(vec![]);
        let error = server
            .client()
            .start_run_with_options(
                RunBeginInput::new("goal").run_id(id),
                CallOptions::default().idempotency_key("recovery-key"),
            )
            .await
            .unwrap_err();
        assert!(matches!(error.failure.error, Error::Input(_)));
        assert_eq!(error.requested_run_id, id);
        assert_eq!(error.call.idempotency_key.as_deref(), Some("recovery-key"));
        assert!(error.started.is_none());
        assert!(server.requests.lock().await.try_recv().is_err());
    }
}

#[tokio::test]
async fn begin_identity_returned_id_and_completion_metadata_are_preserved() {
    let server = Server::new(vec![
        begin("actual"),
        Reply::Json(200, json!({"version":1})),
        complete("actual", "completed"),
    ]);
    let client = Client::builder("org", "ns", "agent")
        .base_url(&server.url)
        .api_key("test-token")
        .user_id("default-user")
        .session_id("default-session")
        .run_id("legacy")
        .build()
        .unwrap();
    let mut run = client
        .start_run_with_options(
            RunBeginInput::new("goal")
                .run_id("requested")
                .user_id("override-user")
                .session_id("override-session"),
            CallOptions::default().request_id("start"),
        )
        .await
        .unwrap();
    assert_eq!(run.id(), "actual");
    assert_eq!(run.started().metadata.request_id, "echoed");
    let started = server.request().await;
    assert_eq!(started.path, "/v1/run.begin");
    assert_eq!(started.body["run_id"], "requested");
    assert_eq!(started.body["user_id"], "override-user");
    assert_eq!(started.body["session_id"], "override-session");
    assert!(!started.headers.contains_key("x-loom-run-id"));
    run.client()
        .memory_set(MemorySetInput::new("key", "value"))
        .await
        .unwrap();
    let written = server.request().await;
    assert_eq!(written.body["run_id"], "actual");
    assert_eq!(written.body["user_id"], "override-user");
    assert_eq!(written.body["session_id"], "override-session");
    assert_eq!(written.headers["x-loom-run-id"], "actual");
    run.used([" key ", "", "key", "other"]).unwrap();
    let done = run.complete("finished").await.unwrap();
    assert_eq!(done.result.data.undelivered.to_string(), "9");
    assert_eq!(done.result.metadata.schema_version.as_deref(), Some("7"));
    assert_eq!(run.completion().unwrap().result.data.run_id, "actual");
    assert_eq!(run.state(), RunState::Closed);
    assert!(run.pending_completion().is_none());
    let finished = server.request().await;
    assert!(!finished.headers.contains_key("x-loom-run-id"));
    assert_eq!(finished.body["user_id"], "override-user");
    assert_eq!(finished.body["session_id"], "override-session");
    assert_eq!(finished.body["memories_used"], json!(["key", "other"]));
    assert_eq!(finished.body["outcome"], "positive");
    assert_eq!(finished.body["confidence"].as_f64(), Some(0.0));
    assert_eq!(finished.body["weight"], 1);
    assert!(matches!(
        run.complete("again").await,
        Err(RunFinishError::State {
            state: RunState::Closed
        })
    ));
    assert!(run
        .client()
        .call::<Value>("memory.get", &json!({"key":"key"}), CallOptions::default())
        .await
        .is_err());
    assert!(run.used(["late"]).is_err());
}

#[tokio::test]
async fn begin_retry_uses_one_uuid_and_failed_begin_keeps_recovery_input() {
    let server = Server::new(vec![
        Reply::Json(503, json!({"detail":{"code":"OVERLOADED"}})),
        begin("replacement"),
        Reply::Json(422, json!({"detail":{"code":"VALIDATION_FAILED"}})),
    ]);
    let mut retry = RetryPolicy::default();
    retry.max_attempts = 2;
    retry.backoff = Duration::ZERO;
    retry.backoff_jitter = 0.0;
    let run = server
        .client()
        .start_run_with_options(
            RunBeginInput::new("goal").run_id("-"),
            CallOptions::default().retry(retry),
        )
        .await
        .unwrap();
    let first = server.request().await;
    let second = server.request().await;
    let requested = first.body["run_id"].as_str().unwrap();
    assert_eq!(requested.len(), 36);
    assert_eq!(first.body["run_id"], second.body["run_id"]);
    assert_eq!(
        first.headers["idempotency-key"],
        second.headers["idempotency-key"]
    );
    assert_eq!(run.id(), "replacement");
    let failure = server.client().start_run("").await.unwrap_err();
    assert!(!failure.requested_run_id.is_empty());
    assert_eq!(
        failure.input.run_id.as_deref(),
        Some(failure.requested_run_id.as_str())
    );
    assert_eq!(failure.input.user_id.as_deref(), Some("-"));
    assert!(matches!(failure.failure.error, Error::Api(_)));
    assert_eq!(server.request().await.body["goal"], "");
}

#[tokio::test]
async fn explicit_used_delivered_and_override_keep_order_without_rewriting_server_counts() {
    for (delivered, override_keys, expected, filtered) in [
        (None, None, vec!["one", "two", "three"], vec![]),
        (Some(vec![]), None, vec![], vec!["one", "two", "three"]),
        (
            Some(vec![" two ", "two"]),
            None,
            vec!["two"],
            vec!["one", "three"],
        ),
        (
            Some(vec!["two"]),
            Some(vec!["three", "two", "two"]),
            vec!["two"],
            vec!["three"],
        ),
        (None, Some(vec![]), vec![], vec![]),
    ] {
        let server = Server::new(vec![begin("run"), complete("run", "completed")]);
        let mut run = server.client().start_run("goal").await.unwrap();
        server.request().await;
        run.used([" one ", "two", "one", " ", "three"]).unwrap();
        if let Some(keys) = delivered {
            run.delivered(keys).unwrap();
        }
        let mut options = RunFinishOptions::completed();
        if let Some(keys) = override_keys {
            options = options.memories_used(keys);
        }
        let result = run
            .finish_with_options(options, CallOptions::default())
            .await
            .unwrap();
        assert_eq!(result.filtered_out, filtered);
        assert_eq!(result.result.data.undelivered.to_string(), "9");
        let sent = server.request().await;
        assert_eq!(sent.body["memories_used"], json!(expected));
        assert!(sent.body.get("memories_delivered").is_none());
    }
}

#[tokio::test]
async fn ask_sources_history_abstention_and_malformed_answers_never_add_reliance() {
    let cases = [
        (json!({}), "synthesized", false, json!(["synthesized"])),
        (json!({}), "precedent", false, json!(["precedent"])),
        (json!({}), "record", false, json!(["record"])),
        (
            json!({"stated_dates_only":true}),
            "record",
            false,
            json!(["dates"]),
        ),
        (
            json!({"known_as_of":null}),
            "record",
            false,
            json!(["null-time"]),
        ),
        (
            json!({"known_as_of":"past"}),
            "record",
            false,
            json!(["past"]),
        ),
        (json!({"as_of":""}), "record", false, json!(["empty-time"])),
        (json!({"version":0}), "record", false, json!(["version"])),
        (json!({}), "record", true, json!(["abstain"])),
        (json!({}), "retrieval_only", false, json!(["retrieval"])),
        (json!({}), "unknown", false, json!(["unknown"])),
        (json!({}), "record", false, json!(["valid", 7])),
    ];
    let mut replies = vec![begin("run")];
    for (input, source, abstain, keys) in &cases {
        let mut reply = answer(source, *abstain, keys.clone());
        let sent = |field: &str| input.get(field).is_some_and(|value| !value.is_null());
        if sent("known_as_of") || sent("as_of") {
            // An answer for the asked time: its coverage block names the clock it read.
            let clock = if sent("known_as_of") {
                "record"
            } else {
                "world"
            };
            if let Reply::Json(_, body) = &mut reply {
                body["coverage"] = json!({"clock": clock});
            }
        }
        replies.push(reply);
    }
    replies.push(complete("run", "completed"));
    let server = Server::new(replies);
    let mut run = server.client().start_run("goal").await.unwrap();
    server.request().await;
    run.delivered([] as [&str; 0]).unwrap();
    for (mut input, _, _, _) in cases {
        input["query"] = json!("question");
        let _: CallResult<Value> = run
            .client()
            .call("memory.ask", &input, CallOptions::default())
            .await
            .unwrap();
        server.request().await;
    }
    run.complete("answer").await.unwrap();
    assert_eq!(server.request().await.body["memories_used"], json!([]));
}

#[tokio::test]
async fn generated_with_options_and_input_send_require_explicit_reliance() {
    let server = Server::new(vec![
        begin("run"),
        answer("record", false, json!([" one ", "", "one"])),
        answer("precedent", false, json!(["two"])),
        answer("synthesized", false, json!(["three"])),
        complete("run", "completed"),
    ]);
    let mut run = server.client().start_run("goal").await.unwrap();
    server.request().await;
    run.client()
        .memory_ask(MemoryAskInput::new("one"))
        .await
        .unwrap();
    server.request().await;
    run.client()
        .memory_ask_with_options(MemoryAskInput::new("two"), CallOptions::default())
        .await
        .unwrap();
    server.request().await;
    MemoryAskInput::new("three")
        .send(run.client(), CallOptions::default())
        .await
        .unwrap();
    server.request().await;
    run.used(["two"]).unwrap();
    let result = run.complete("answer").await.unwrap();
    assert!(result.filtered_out.is_empty());
    assert_eq!(server.request().await.body["memories_used"], json!(["two"]));
}

#[tokio::test]
async fn key_limit_is_checked_after_filtering_and_explicit_override_recovers() {
    for delivered in [false, true] {
        let server = Server::new(vec![begin("run"), complete("run", "completed")]);
        let mut run = server.client().start_run("goal").await.unwrap();
        server.request().await;
        run.used((0..501).map(|n| format!("key-{n}"))).unwrap();
        if delivered {
            run.delivered(["key-0"]).unwrap();
            let done = run.complete("answer").await.unwrap();
            assert_eq!(done.filtered_out.len(), 500);
            assert_eq!(
                server.request().await.body["memories_used"],
                json!(["key-0"])
            );
        } else {
            assert!(matches!(
                run.complete("answer").await,
                Err(RunFinishError::Input { .. })
            ));
            assert_eq!(run.state(), RunState::Active);
            assert!(run.pending_completion().is_none());
            let done = run
                .finish_with_options(
                    RunFinishOptions::completed()
                        .memories_used((0..500).map(|n| format!("key-{n}"))),
                    CallOptions::default(),
                )
                .await
                .unwrap();
            assert!(done.filtered_out.is_empty());
            assert_eq!(
                server.request().await.body["memories_used"]
                    .as_array()
                    .unwrap()
                    .len(),
                500
            );
        }
    }
}

#[tokio::test]
async fn preflight_errors_leave_active_and_unicode_length_counts_characters() {
    let server = Server::new(vec![begin("run"), complete("run", "completed")]);
    let mut run = server.client().start_run("goal").await.unwrap();
    server.request().await;
    let invalid = [
        RunFinishOptions::completed().final_response("x".repeat(8001)),
        RunFinishOptions::completed().confidence(f64::NAN),
        RunFinishOptions::completed().confidence(f64::INFINITY),
        RunFinishOptions::completed().confidence(-0.1),
        RunFinishOptions::completed().confidence(1.1),
        RunFinishOptions::completed().weight(0),
        RunFinishOptions::completed().weight(101),
        RunFinishOptions::completed().duration_ms(-1),
        RunFinishOptions::completed().reflection(RunReflection::new().lessons(["lesson"])),
        RunFinishOptions::completed()
            .reflection(RunReflection::new().lessons(["lesson"]).evidence([" "])),
        RunFinishOptions::completed()
            .reflection(RunReflection::new().what_worked((0..21).map(|_| "item"))),
        RunFinishOptions::completed()
            .reflection(RunReflection::new().evidence((0..51).map(|_| "key"))),
        RunFinishOptions::completed().reflection(RunReflection::new().expires_in_days(3651)),
        RunFinishOptions::completed().reflection(RunReflection::new().confidence(f64::NAN)),
    ];
    for options in invalid {
        assert!(matches!(
            run.finish_with_options(options, CallOptions::default())
                .await,
            Err(RunFinishError::Input { .. })
        ));
        assert_eq!(run.state(), RunState::Active);
    }
    for call in [
        CallOptions::default().idempotency_key("not-replayable"),
        CallOptions::default().timeout(Duration::ZERO),
        CallOptions::default().request_id("invalid request"),
    ] {
        assert!(run
            .finish_with_options(RunFinishOptions::completed(), call)
            .await
            .is_err());
        assert_eq!(run.state(), RunState::Active);
    }
    run.complete("\u{00e9}".repeat(8000)).await.unwrap();
    assert_eq!(
        server.request().await.body["final_response"]
            .as_str()
            .unwrap()
            .chars()
            .count(),
        8000
    );
}

#[tokio::test]
async fn retrying_a_lost_begin_preserves_server_duration() {
    let server = Server::new(vec![
        Reply::Disconnect,
        Reply::Json(
            200,
            json!({"run_id":"run", "started_at":"2020-01-01T00:00:00Z", "status":"active"}),
        ),
        complete("run", "completed"),
    ]);
    let client = server.client().with_retry(RetryPolicy::disabled()).unwrap();
    let input = RunBeginInput::new("goal").run_id("run");
    let error = client
        .start_run_with_options(input, CallOptions::default())
        .await
        .unwrap_err();
    let first = server.request().await;
    let mut run = client
        .start_run_with_options(*error.input, *error.call)
        .await
        .unwrap();
    assert_eq!(server.request().await.body, first.body);
    assert_eq!(run.started().data.started_at, "2020-01-01T00:00:00Z");
    let done = run.complete("done").await.unwrap();
    assert!(server.request().await.body.get("duration_ms").is_none());
    assert_eq!(done.result.data.duration_ms, 12.into());
}

#[tokio::test]
async fn lost_replacement_begin_reuses_the_original_replay_key() {
    for explicit in [false, true] {
        let server = Server::new(vec![
            Reply::LostBegin("replacement-run".into()),
            Reply::ReplayBegin,
        ]);
        let client = server.client().with_retry(RetryPolicy::disabled()).unwrap();
        let mut options = CallOptions::default()
            .timeout(Duration::from_secs(3))
            .retry(RetryPolicy::disabled())
            .request_id("recovery-rid");
        if explicit {
            options = options.idempotency_key("recovery-key");
        }
        let error = client
            .start_run_with_options(RunBeginInput::new("goal").run_id("occupied-run"), options)
            .await
            .unwrap_err();
        let first = server.request().await;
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
            .await
            .unwrap();
        let replay = server.request().await;
        assert_eq!(run.id(), "replacement-run");
        assert_eq!(run.started().data.started_at, "start");
        assert_eq!(first.body, replay.body);
        assert_eq!(
            first.headers["idempotency-key"],
            replay.headers["idempotency-key"]
        );
        assert_eq!(server.creations.load(Ordering::Relaxed), 1);
    }
}

#[tokio::test]
async fn locally_refused_begin_preserves_supplied_options_without_dispatch() {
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
            .await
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
        assert!(server.requests.lock().await.try_recv().is_err());
    }
}

#[tokio::test]
async fn abandoned_parent_begin_preserves_prepared_recovery_without_dispatch() {
    let server = Server::new(vec![begin("parent")]);
    let parent = server.client().start_run("goal").await.unwrap();
    server.request().await;
    let client = parent.client().clone();
    drop(parent);
    let error = client
        .start_run_with_options(
            RunBeginInput::new("child"),
            CallOptions::default()
                .idempotency_key("recovery-key")
                .request_id("recovery-rid"),
        )
        .await
        .unwrap_err();
    assert!(matches!(error.failure.error, Error::Input(_)));
    assert_eq!(error.call.idempotency_key.as_deref(), Some("recovery-key"));
    assert_eq!(error.call.request_id.as_deref(), Some("recovery-rid"));
    assert!(error.started.is_none());
    assert!(error.failure.metadata.is_none());
    assert!(server.requests.lock().await.try_recv().is_err());
}

#[tokio::test]
async fn duration_overflow_is_refused_before_completion_and_maximum_is_accepted() {
    let server = Server::new(vec![begin("run"), complete("run", "completed")]);
    let mut run = server.client().start_run("goal").await.unwrap();
    server.request().await;
    for value in ["18446744073709551616", "184467440737095516160"] {
        let duration: Integer = serde_json::from_str(value).unwrap();
        assert!(matches!(
            run.finish_with_options(
                RunFinishOptions::completed().duration_ms(duration),
                CallOptions::default(),
            )
            .await,
            Err(RunFinishError::Input { .. })
        ));
        assert_eq!(run.state(), RunState::Active);
        assert!(run.pending_completion().is_none());
        assert!(matches!(
            server.requests.lock().await.try_recv(),
            Err(mpsc::error::TryRecvError::Empty)
        ));
    }
    run.finish_with_options(
        RunFinishOptions::completed().duration_ms(u64::MAX),
        CallOptions::default(),
    )
    .await
    .unwrap();
    assert_eq!(server.request().await.body["duration_ms"], json!(u64::MAX));
}

#[tokio::test]
async fn status_defaults_and_advanced_fields_preserve_generated_contracts() {
    for status in ["completed", "failed", "cancelled"] {
        let server = Server::new(vec![begin("run"), complete("run", status)]);
        let mut run = server.client().start_run("goal").await.unwrap();
        server.request().await;
        if status == "completed" {
            run.complete("done").await.unwrap();
        } else if status == "failed" {
            run.fail().await.unwrap();
        } else {
            run.cancel().await.unwrap();
        }
        let sent = server.request().await;
        assert_eq!(sent.body["status"], status);
        assert!(sent.body.get("duration_ms").is_none());
        if status == "failed" {
            assert_eq!(sent.body["outcome"], "negative");
        } else if status == "cancelled" {
            assert!(sent.body.get("outcome").is_none());
        }
    }
    let server = Server::new(vec![begin("run"), complete("run", "failed")]);
    let mut run = server.client().start_run("goal").await.unwrap();
    server.request().await;
    let huge: Integer = u64::MAX.into();
    run.finish_with_options(
        RunFinishOptions::failed()
            .final_response("private-answer")
            .confidence(0.8)
            .weight(100)
            .duration_ms(huge.clone())
            .outcome(RunCompleteInputOutcome::None)
            .metadata(HashMap::from([(
                "private-meta".into(),
                json!("private-value"),
            )]))
            .reflection(
                RunReflection::new()
                    .lessons(["private-lesson"])
                    .evidence(["private-key"]),
            )
            .retain(RunCompleteInputRetain::Expire),
        CallOptions::default(),
    )
    .await
    .unwrap();
    let sent = server.request().await;
    assert_eq!(
        sent.body["duration_ms"],
        serde_json::to_value(huge).unwrap()
    );
    assert_eq!(sent.body["weight"], 100);
    assert_eq!(sent.body["confidence"], 0.8);
    assert_eq!(sent.body["outcome"], "none");
    assert_eq!(sent.body["retain"], "expire");
    assert_eq!(
        sent.body["reflection"]["lessons"],
        json!(["private-lesson"])
    );
    assert_eq!(sent.body["metadata"]["private-meta"], "private-value");
    for debug in [
        format!("{run:?}"),
        format!("{:?}", run.completion().unwrap()),
        format!(
            "{:?}",
            RunFinishOptions::completed()
                .final_response("private-answer")
                .memories_used(["private-key"])
        ),
    ] {
        for private in [
            "private-answer",
            "private-key",
            "private-meta",
            "private-written",
        ] {
            assert!(!debug.contains(private), "{debug}");
        }
    }
}

#[tokio::test]
async fn response_body_and_future_drop_release_admission_without_finishing_early() {
    let server = Server::new(vec![
        begin("run"),
        Reply::Hold,
        complete("run", "completed"),
    ]);
    let mut run = server.client().start_run("goal").await.unwrap();
    server.request().await;
    let bound = run.client().clone();
    let task = tokio::spawn(async move {
        bound
            .call::<Value>("memory.get", &json!({"key":"key"}), CallOptions::default())
            .await
    });
    server.request().await;
    assert!(matches!(
        run.complete("answer").await,
        Err(RunFinishError::Busy { .. })
    ));
    assert_eq!(run.state(), RunState::Active);
    task.abort();
    assert!(task.await.unwrap_err().is_cancelled());
    run.complete("answer").await.unwrap();
    server.request().await;
}

#[tokio::test]
async fn completion_disconnect_and_cancel_after_send_are_unknown_and_not_replayed() {
    for reply in [
        Reply::Disconnect,
        Reply::Json(503, json!({"detail":{"code":"OVERLOADED"}})),
        Reply::Json(200, json!({"run_id":"run"})),
    ] {
        let server = Server::new(vec![begin("run"), reply]);
        let mut run = server.client().start_run("goal").await.unwrap();
        server.request().await;
        run.used(["private-key"]).unwrap();
        let error = run.complete("private-answer").await.unwrap_err();
        assert_eq!(run.state(), RunState::CompletionUnknown);
        let RunFinishError::Call { input, failure } = &error else {
            panic!("{error:?}")
        };
        assert_eq!(input.final_response.as_deref(), Some("private-answer"));
        assert!(failure.metadata.is_some());
        assert_eq!(run.pending_completion().unwrap(), input.as_ref());
        assert!(!format!("{error:?}").contains("private-answer"));
        assert!(!format!("{error:?}").contains("private-key"));
        assert!(run.fail().await.is_err());
        let request = server.request().await;
        assert_eq!(request.headers["x-loom-retry-count"], "0");
    }
    let server = Server::new(vec![begin("run"), Reply::Hold]);
    let mut run = server.client().start_run("goal").await.unwrap();
    server.request().await;
    {
        let future = run.complete("cancelled-future");
        tokio::pin!(future);
        tokio::select! {
            _ = &mut future => panic!("completion should remain pending"),
            _ = server.request() => {}
        }
    }
    assert_eq!(run.state(), RunState::CompletionUnknown);
    assert_eq!(
        run.pending_completion().unwrap().final_response.as_deref(),
        Some("cancelled-future")
    );
    assert!(run.cancel().await.is_err());
}

#[tokio::test]
async fn completion_connect_refusal_allows_corrected_completion() {
    let server = Server::new(vec![begin("run")]);
    let address = server.url.trim_start_matches("http://").to_owned();
    let client = Client::builder("org", "ns", "agent")
        .base_url(&server.url)
        .api_key("token")
        .retry(RetryPolicy::disabled())
        .build()
        .unwrap();
    let mut run = client.start_run("goal").await.unwrap();
    server.request().await;
    drop(server);
    let error = run.complete("first").await.unwrap_err();
    assert!(matches!(
        error,
        RunFinishError::Call { failure, .. }
            if matches!(&failure.error, Error::Transport(error) if error.is_connect())
    ));
    assert_eq!(run.state(), RunState::Active);
    assert!(run.pending_completion().is_none());
    let server = Server::with_listener(
        TcpListener::bind(address).unwrap(),
        vec![complete("run", "completed")],
    );
    run.complete("corrected").await.unwrap();
    assert_eq!(server.request().await.body["final_response"], "corrected");
}

#[tokio::test]
async fn completion_admission_refusals_allow_corrected_completion() {
    for (status, code) in [
        (400, "IDENTITY_INCOMPLETE"),
        (401, "AUTH_INVALID"),
        (403, "AUTH_INSUFFICIENT"),
        (403, "POLICY_FORBIDDEN"),
        (408, "REQUEST_TIMEOUT"),
        (429, "RATE_LIMITED"),
        (503, "AUTH_UNAVAILABLE"),
    ] {
        let server = Server::new(vec![
            begin("run"),
            Reply::Json(status, json!({"detail":{"code":code}})),
            complete("run", "completed"),
        ]);
        let client = Client::builder("org", "ns", "agent")
            .base_url(&server.url)
            .api_key("token")
            .retry(RetryPolicy::disabled())
            .pacing(false)
            .build()
            .unwrap();
        let mut run = client.start_run("goal").await.unwrap();
        server.request().await;
        assert!(matches!(
            run.complete("first").await,
            Err(RunFinishError::Call { failure, .. })
                if matches!(&failure.error, Error::Api(error) if error.status == status)
        ));
        server.request().await;
        assert_eq!(run.state(), RunState::Active, "{status}");
        assert!(run.pending_completion().is_none());
        run.complete("corrected").await.unwrap();
        assert_eq!(server.request().await.body["final_response"], "corrected");
    }
}

#[tokio::test]
async fn identity_refusal_allows_completion_after_credential_correction() {
    struct CurrentToken(std::sync::Mutex<&'static str>);

    impl CredentialProvider for CurrentToken {
        fn token(&self) -> CredentialFuture<'_> {
            let token = self.0.lock().unwrap().to_string();
            Box::pin(async move { Ok(token) })
        }
    }

    let server = Server::new(vec![
        begin("run"),
        Reply::Json(400, json!({"detail":{"code":"IDENTITY_INCOMPLETE"}})),
        complete("run", "completed"),
    ]);
    let provider = Arc::new(CurrentToken(std::sync::Mutex::new("namespace-token")));
    let client = Client::builder("org", "ns", "agent")
        .base_url(&server.url)
        .credential_provider(provider.clone())
        .retry(RetryPolicy::disabled())
        .build()
        .unwrap();
    let mut run = client
        .start_run_with_options(
            RunBeginInput::new("goal").user_id("user"),
            CallOptions::default(),
        )
        .await
        .unwrap();
    assert_eq!(
        server.request().await.headers["authorization"],
        "Bearer namespace-token"
    );
    *provider.0.lock().unwrap() = "own-session-token";
    assert!(run.complete("first").await.is_err());
    let refused = server.request().await;
    assert_eq!(refused.headers["authorization"], "Bearer own-session-token");
    assert_eq!(refused.body["session_id"], "-");
    assert_eq!(run.state(), RunState::Active);
    assert!(run.pending_completion().is_none());
    *provider.0.lock().unwrap() = "namespace-token";
    run.complete("corrected").await.unwrap();
    let corrected = server.request().await;
    assert_eq!(corrected.headers["authorization"], "Bearer namespace-token");
    assert_eq!(corrected.body["final_response"], "corrected");
}

#[tokio::test]
async fn unrecognized_and_truncated_completion_refusals_remain_unknown() {
    for reply in [
        Reply::Json(400, json!({"detail":{"code":"INVALID_INPUT"}})),
        Reply::Json(500, json!({"detail":{"code":"IDENTITY_INCOMPLETE"}})),
        Reply::Json(403, json!({"detail":{"code":"IDENTITY_INCOMPLETE"}})),
        Reply::Json(403, json!({"detail":{"code":"FORBIDDEN"}})),
        Reply::Json(403, json!({"detail":"Forbidden"})),
        Reply::Json(500, json!({"detail":{"code":"POLICY_FORBIDDEN"}})),
        Reply::Truncated(403),
    ] {
        let server = Server::new(vec![begin("run"), reply]);
        let mut run = server.client().start_run("goal").await.unwrap();
        server.request().await;
        assert!(run.complete("first").await.is_err());
        server.request().await;
        assert_eq!(run.state(), RunState::CompletionUnknown);
        assert_eq!(
            run.pending_completion().unwrap().final_response.as_deref(),
            Some("first")
        );
        assert!(run.complete("again").await.is_err());
    }
}

#[tokio::test]
async fn admission_recovery_followed_by_ambiguous_completion_stays_unknown() {
    for (status, code) in [
        (400, "IDENTITY_INCOMPLETE"),
        (403, "AUTH_INSUFFICIENT"),
        (403, "POLICY_FORBIDDEN"),
    ] {
        let server = Server::new(vec![
            begin("run"),
            Reply::Json(status, json!({"detail":{"code":code}})),
            Reply::Disconnect,
        ]);
        let mut run = server.client().start_run("goal").await.unwrap();
        server.request().await;
        assert!(run.complete("first").await.is_err());
        server.request().await;
        assert_eq!(run.state(), RunState::Active);
        assert!(run.complete("corrected").await.is_err());
        server.request().await;
        assert_eq!(run.state(), RunState::CompletionUnknown);
        assert_eq!(
            run.pending_completion().unwrap().final_response.as_deref(),
            Some("corrected")
        );
        assert!(run.complete("again").await.is_err());
    }
}

#[tokio::test]
async fn truncated_admission_refusal_body_allows_completion() {
    for status in [401, 408, 429] {
        let server = Server::new(vec![
            begin("run"),
            Reply::Truncated(status),
            complete("run", "completed"),
        ]);
        let mut run = server.client().start_run("goal").await.unwrap();
        server.request().await;
        let error = run.complete("first").await.unwrap_err();
        let RunFinishError::Call { failure, .. } = error else {
            panic!("expected body failure");
        };
        assert!(matches!(failure.error, Error::Transport(_)));
        assert_eq!(failure.metadata.unwrap().status, Some(status));
        server.request().await;
        assert_eq!(run.state(), RunState::Active, "{status}");
        run.complete("corrected").await.unwrap();
        server.request().await;
    }
}

#[tokio::test]
async fn ambiguous_send_after_safe_completion_retry_stays_unknown() {
    for (status, code) in [(408, "REQUEST_TIMEOUT"), (503, "AUTH_UNAVAILABLE")] {
        let server = Server::new(vec![
            begin("run"),
            Reply::Json(status, json!({"detail":{"code":code}})),
            Reply::Disconnect,
        ]);
        let mut retry = RetryPolicy::default();
        retry.backoff = Duration::ZERO;
        retry.backoff_jitter = 0.0;
        let client = Client::builder("org", "ns", "agent")
            .base_url(&server.url)
            .api_key("token")
            .retry(retry)
            .build()
            .unwrap();
        let mut run = client.start_run("goal").await.unwrap();
        server.request().await;
        assert!(run.complete("first").await.is_err());
        assert_eq!(server.request().await.headers["x-loom-retry-count"], "0");
        assert_eq!(server.request().await.headers["x-loom-retry-count"], "1");
        assert_eq!(run.state(), RunState::CompletionUnknown);
        assert_eq!(
            run.pending_completion().unwrap().final_response.as_deref(),
            Some("first")
        );
        assert!(run.complete("again").await.is_err());
    }
}

struct CredentialsGate {
    fail: AtomicBool,
    pause: AtomicBool,
    entered: std::sync::Mutex<Option<tokio::sync::oneshot::Sender<()>>>,
    release: std::sync::Mutex<Option<tokio::sync::oneshot::Receiver<()>>>,
}

impl CredentialProvider for CredentialsGate {
    fn refresh<'a>(&'a self, _rejected: &'a str) -> CredentialFuture<'a> {
        Box::pin(async {
            self.entered
                .lock()
                .unwrap()
                .take()
                .unwrap()
                .send(())
                .unwrap();
            let release = self.release.lock().unwrap().take().unwrap();
            release.await.unwrap();
            self.token().await
        })
    }

    fn token(&self) -> CredentialFuture<'_> {
        Box::pin(async {
            if self.pause.swap(false, Ordering::SeqCst) {
                let entered = self.entered.lock().unwrap().take().unwrap();
                let release = self.release.lock().unwrap().take().unwrap();
                entered.send(()).unwrap();
                release.await.unwrap();
            }
            if self.fail.load(Ordering::SeqCst) {
                return Err(Error::Configuration("provider unavailable".into()));
            }
            Ok("test-token".into())
        })
    }
}

#[tokio::test]
async fn cancellation_during_rejected_completion_refresh_allows_completion() {
    let server = Server::new(vec![
        begin("run"),
        Reply::Json(401, json!({"detail":{"code":"AUTH_INVALID"}})),
        complete("run", "completed"),
    ]);
    let (entered_tx, entered_rx) = tokio::sync::oneshot::channel();
    let (release_tx, release_rx) = tokio::sync::oneshot::channel();
    let provider = Arc::new(CredentialsGate {
        fail: AtomicBool::new(false),
        pause: AtomicBool::new(false),
        entered: std::sync::Mutex::new(Some(entered_tx)),
        release: std::sync::Mutex::new(Some(release_rx)),
    });
    let client = Client::builder("org", "ns", "agent")
        .base_url(&server.url)
        .credential_provider(provider)
        .build()
        .unwrap();
    let mut run = client.start_run("goal").await.unwrap();
    server.request().await;
    {
        let future = run.complete("first");
        tokio::pin!(future);
        tokio::select! {
            _ = &mut future => panic!("refresh should remain pending"),
            result = entered_rx => result.unwrap(),
        }
    }
    assert_eq!(run.state(), RunState::Active);
    release_tx.send(()).unwrap();
    server.request().await;
    run.complete("corrected").await.unwrap();
    server.request().await;
}

#[tokio::test]
async fn credential_failure_and_cancellation_before_send_allow_corrected_completion() {
    for cancelled in [false, true] {
        let server = Server::new(vec![begin("run"), complete("run", "completed")]);
        let (entered_tx, entered_rx) = tokio::sync::oneshot::channel();
        let (release_tx, release_rx) = tokio::sync::oneshot::channel();
        let provider = Arc::new(CredentialsGate {
            fail: AtomicBool::new(false),
            pause: AtomicBool::new(false),
            entered: std::sync::Mutex::new(Some(entered_tx)),
            release: std::sync::Mutex::new(Some(release_rx)),
        });
        let client = Client::builder("org", "ns", "agent")
            .base_url(&server.url)
            .credential_provider(provider.clone())
            .build()
            .unwrap();
        let mut run = client.start_run("goal").await.unwrap();
        server.request().await;
        run.used(["key"]).unwrap();
        if cancelled {
            provider.pause.store(true, Ordering::SeqCst);
            {
                let future = run.complete("first");
                tokio::pin!(future);
                tokio::select! {
                    _ = &mut future => panic!("credential acquisition should be pending"),
                    result = entered_rx => result.unwrap(),
                }
            }
            release_tx.send(()).unwrap();
        } else {
            provider.fail.store(true, Ordering::SeqCst);
            let error = run.complete("first").await.unwrap_err();
            let RunFinishError::Call { failure, .. } = error else {
                panic!("expected call failure")
            };
            assert!(matches!(failure.error, Error::Configuration(_)));
            assert!(failure.metadata.is_none());
            provider.fail.store(false, Ordering::SeqCst);
        }
        assert_eq!(run.state(), RunState::Active);
        assert!(run.pending_completion().is_none());
        run.complete("corrected").await.unwrap();
        let sent = server.request().await;
        assert_eq!(sent.body["final_response"], "corrected");
        assert_eq!(sent.body["memories_used"], json!(["key"]));
        assert_eq!(sent.headers["x-loom-retry-count"], "0");
    }
}

#[tokio::test]
async fn owner_drop_preserves_admitted_permission_fetch_after_credentials_resume() {
    let server = Server::new(vec![
        begin("run"),
        Reply::Json(
            200,
            json!({"build_commit":"base","schema_version":"1","ops":[]}),
        ),
    ]);
    let (entered_tx, entered_rx) = tokio::sync::oneshot::channel();
    let (release_tx, release_rx) = tokio::sync::oneshot::channel();
    let provider = Arc::new(CredentialsGate {
        fail: AtomicBool::new(false),
        pause: AtomicBool::new(false),
        entered: std::sync::Mutex::new(Some(entered_tx)),
        release: std::sync::Mutex::new(Some(release_rx)),
    });
    let root = Client::builder("org", "ns", "agent")
        .base_url(&server.url)
        .credential_provider(provider.clone())
        .build()
        .unwrap();
    let run = root.start_run("task").await.unwrap();
    server.request().await;
    provider.pause.store(true, Ordering::SeqCst);
    let bound = run.client().clone();
    let abandoned = bound.clone();
    let pending = tokio::spawn(async move { bound.permissions(Duration::ZERO).await });
    entered_rx.await.unwrap();
    drop(run);
    assert!(abandoned.permissions(Duration::ZERO).await.is_err());
    release_tx.send(()).unwrap();
    pending.await.unwrap().unwrap();
    let sent = server.request().await;
    assert_eq!(sent.path, "/v1/ops.capabilities");
    assert_eq!(sent.headers["x-loom-run-id"], "run");
}

#[tokio::test]
async fn permission_authentication_is_admitted_before_credentials_are_ready() {
    for permissions in [true, false] {
        let server = Server::new(vec![begin("run"), complete("run", "completed")]);
        let (entered_tx, entered_rx) = tokio::sync::oneshot::channel();
        let (release_tx, release_rx) = tokio::sync::oneshot::channel();
        let provider = Arc::new(CredentialsGate {
            fail: AtomicBool::new(false),
            pause: AtomicBool::new(false),
            entered: std::sync::Mutex::new(Some(entered_tx)),
            release: std::sync::Mutex::new(Some(release_rx)),
        });
        let root = Client::builder("org", "ns", "agent")
            .base_url(&server.url)
            .credential_provider(provider.clone())
            .build()
            .unwrap();
        let mut run = root.start_run("task").await.unwrap();
        server.request().await;
        provider.pause.store(true, Ordering::SeqCst);
        let bound = run.client().clone();
        let pending = tokio::spawn(async move {
            if permissions {
                bound.permissions(Duration::ZERO).await.map(|_| ())
            } else {
                bound.can_call("unknown.op").await.map(|_| ())
            }
        });
        entered_rx.await.unwrap();
        assert!(matches!(
            run.complete("too early").await,
            Err(RunFinishError::Busy { .. })
        ));
        pending.abort();
        assert!(pending.await.unwrap_err().is_cancelled());
        let _ = release_tx.send(());
        run.complete("done").await.unwrap();
    }
}

#[tokio::test]
async fn ingestion_poll_sleep_holds_admission_until_the_waiter_is_cancelled() {
    let server = Server::new(vec![
        begin("run"),
        Reply::Json(
            200,
            json!({"found":true, "ingestion_id":"job", "state":"queued"}),
        ),
        complete("run", "completed"),
    ]);
    let mut run = server
        .client()
        .start_run("wait for ingestion")
        .await
        .unwrap();
    server.request().await;
    let bound = run.client().clone();
    let waiter = tokio::spawn(async move {
        bound
            .knowledge_wait_for_ingest_with_options(
                "job",
                clickhouse_loom::IngestWaitOptions::default()
                    .poll_interval(Duration::from_secs(3600)),
            )
            .await
    });
    let status = server.request().await;
    assert_eq!(status.path, "/v1/knowledge.ingest_status");
    assert_eq!(status.headers["x-loom-run-id"], "run");
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        match run.complete("too early").await {
            // The HTTP permit has dropped; only the composite wait remains.
            Err(RunFinishError::Busy { in_flight: 1 }) => break,
            Err(RunFinishError::Busy { .. }) if Instant::now() < deadline => {
                tokio::task::yield_now().await;
            }
            other => panic!("waiter did not retain its admission: {other:?}"),
        }
    }
    assert_eq!(run.state(), RunState::Active);
    waiter.abort();
    assert!(waiter.await.unwrap_err().is_cancelled());
    run.complete("done").await.unwrap();
    assert_eq!(server.request().await.path, "/v1/run.complete");
}
