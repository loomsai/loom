use std::{
    collections::HashMap,
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

use clickhouse_loom::{
    Client, Error, ErrorCategory, ErrorKind, RetryPolicy, RetryTimeouts, SearchRequest, SetRequest,
};
use serde_json::{json, Value};
use tokio::{
    process::Command,
    sync::{mpsc, Mutex},
};

const VERSION: u64 = 1_790_000_000_000_000_123;

#[path = "network_cases/mod.rs"]
mod network;

#[path = "call_options/mod.rs"]
mod call_options;

#[path = "first_phase/mod.rs"]
mod first_phase;

#[path = "full_registry/mod.rs"]
mod full_registry;

#[path = "probe/mod.rs"]
mod probe;

#[path = "update_filters/mod.rs"]
mod update_filters;

#[path = "review_regressions/mod.rs"]
mod review_regressions;

#[path = "onboarding_review/mod.rs"]
mod onboarding_review;

#[path = "routes/mod.rs"]
mod routes;

#[path = "assistant_stream/mod.rs"]
mod assistant_stream;

#[path = "run_binding/mod.rs"]
mod run_binding;

#[path = "retry_scope/mod.rs"]
mod retry_scope;

#[path = "auth_renewal/mod.rs"]
mod auth_renewal;

#[path = "auth_retry_review/mod.rs"]
mod auth_retry_review;

#[path = "machine_auth/mod.rs"]
mod machine_auth;

#[path = "builder_compatibility/mod.rs"]
mod builder_compatibility;

#[path = "knowledge_files/mod.rs"]
mod knowledge_files;

#[path = "session_protection/mod.rs"]
mod session_protection;

#[path = "model_tools/mod.rs"]
mod model_tools;

#[path = "read_parity/mod.rs"]
mod read_parity;

#[cfg(feature = "blocking")]
#[path = "blocking_cases/mod.rs"]
mod blocking_cases;

struct Request {
    line: String,
    headers: HashMap<String, String>,
    /// Every header line in order, names lower-cased: `headers` keeps only the last
    /// value of a name, so it cannot show a header sent twice.
    header_lines: Vec<(String, String)>,
    body: Value,
    /// The body as sent, which a route outside the op registry may not encode as JSON.
    raw: Vec<u8>,
}

struct Server {
    url: String,
    requests: Mutex<mpsc::UnboundedReceiver<Request>>,
    stop: Arc<AtomicBool>,
    worker: Option<JoinHandle<()>>,
}

impl Server {
    fn new(responses: Vec<String>) -> Self {
        Self::respond_with(|_| responses)
    }

    fn respond_with(make: impl FnOnce(&str) -> Vec<String>) -> Self {
        Self::respond_with_gate(make, None)
    }

    fn with_response_gate(
        responses: Vec<String>,
        index: usize,
    ) -> (Self, std::sync::mpsc::Sender<()>) {
        let (release, wait) = std::sync::mpsc::channel();
        (
            Self::respond_with_gate(|_| responses, Some((index, wait))),
            release,
        )
    }

    fn respond_with_gate(
        make: impl FnOnce(&str) -> Vec<String>,
        mut gate: Option<(usize, std::sync::mpsc::Receiver<()>)>,
    ) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let responses = make(&url);
        listener.set_nonblocking(true).unwrap();
        let (sender, requests) = mpsc::unbounded_channel();
        let stop = Arc::new(AtomicBool::new(false));
        let stopped = stop.clone();
        let worker = thread::spawn(move || {
            let mut paired: Option<TcpStream> = None;
            let mut held_bodies = Vec::new();
            for (index, response) in responses.into_iter().enumerate() {
                let deadline = Instant::now() + Duration::from_secs(5);
                let mut stream = loop {
                    if stopped.load(Ordering::Relaxed) || Instant::now() >= deadline {
                        return;
                    }
                    match listener.accept() {
                        Ok((stream, _)) => break stream,
                        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                            thread::park_timeout(Duration::from_millis(5));
                        }
                        Err(e) => panic!("accept: {e}"),
                    }
                };
                // Accepted sockets inherit nonblocking mode on some platforms.
                stream.set_nonblocking(false).unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                stream
                    .set_write_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                let request = read_request(&mut stream);
                if response == "close" {
                    // Answer nothing: the client sees a connection closed before a response.
                    sender.send(request).unwrap();
                    drop(stream);
                    continue;
                }
                if matches!(response.as_str(), "hold-body" | "hold-sse") {
                    let headers = if response == "hold-sse" {
                        b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nContent-Type: text/event-stream\r\n\r\n".as_slice()
                    } else {
                        b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n".as_slice()
                    };
                    stream.write_all(headers).unwrap();
                    // Keep the body pending while accepting the next connection.
                    held_bodies.push(stream);
                    sender.send(request).unwrap();
                    continue;
                }
                sender.send(request).unwrap();
                if gate.as_ref().is_some_and(|(held, _)| *held == index) {
                    let (_, wait) = gate.take().unwrap();
                    wait.recv_timeout(Duration::from_secs(5)).unwrap();
                }
                if response == "hold" {
                    thread::park_timeout(Duration::from_millis(250));
                } else if response == "pair" {
                    // Neither request completes until both connections arrive.
                    paired = Some(stream);
                } else {
                    let response = if let Some(response) = response.strip_prefix("delayed:") {
                        thread::park_timeout(Duration::from_millis(250));
                        response
                    } else {
                        &response
                    };
                    stream.write_all(response.as_bytes()).unwrap();
                    if let Some(mut first) = paired.take() {
                        first.write_all(response.as_bytes()).unwrap();
                    }
                }
            }
            if !held_bodies.is_empty() {
                // A fixture with no further requests must still withhold its body.
                while !stopped.load(Ordering::Relaxed) {
                    thread::park();
                }
            }
        });
        Self {
            url,
            requests: Mutex::new(requests),
            stop,
            worker: Some(worker),
        }
    }

    fn client(&self) -> Client {
        Client::builder("org", "ns", "bot")
            .base_url(&self.url)
            .api_key("")
            .build()
            .unwrap()
    }

    async fn request(&self) -> Request {
        tokio::time::timeout(Duration::from_secs(5), self.requests.lock().await.recv())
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
            let _ = worker.join();
        }
    }
}

fn read_request(stream: &mut TcpStream) -> Request {
    let mut reader = BufReader::new(stream);
    let mut line = String::new();
    reader.read_line(&mut line).unwrap();
    let mut headers = HashMap::new();
    let mut header_lines = Vec::new();
    loop {
        let mut header = String::new();
        reader.read_line(&mut header).unwrap();
        if header == "\r\n" {
            break;
        }
        let (key, value) = header.split_once(':').unwrap();
        header_lines.push((key.to_ascii_lowercase(), value.trim().to_owned()));
        headers.insert(key.to_ascii_lowercase(), value.trim().to_owned());
    }
    let len: usize = headers
        .get("content-length")
        .and_then(|value| value.parse().ok())
        .unwrap_or(0);
    let mut raw = vec![0; len];
    reader.read_exact(&mut raw).unwrap();
    Request {
        line: line.trim().into(),
        headers,
        header_lines,
        body: serde_json::from_slice(&raw).unwrap_or(Value::Null),
        raw,
    }
}

fn response(status: u16, body: impl ToString, headers: &str) -> String {
    let body = body.to_string();
    format!(
        "HTTP/1.1 {status} Test\r\nContent-Length: {}\r\nConnection: close\r\n{headers}\r\n{body}",
        body.len()
    )
}

#[tokio::test]
async fn four_operations_use_post_json_and_bound_identity() {
    let server = Server::new(vec![
        response(200, json!({"version":VERSION,"memory_id":"row"}), ""),
        response(
            200,
            json!({"found":true,"version":VERSION,"value":{"count":VERSION},"future_field":42}),
            "",
        ),
        response(
            200,
            json!({"embedding_model":"embed","results":[{"memory_key":"key","memory_type":"semantic",
                "content_excerpt":"The user prefers short answers.",
                "distance":0.1,"similarity":0.9,"version":VERSION}]}),
            "",
        ),
        response(200, json!({"tombstoned":true,"version":VERSION}), ""),
    ]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("test-token")
        .user_id("user")
        .session_id("session")
        .build()
        .unwrap();
    let set = SetRequest::new("key", json!({"count": VERSION}))
        .confidence(0.0)
        .ttl_seconds(0)
        .tags(Vec::<String>::new())
        .if_match_sha256("hash");
    let written = client.set(set).await.unwrap();
    assert_eq!(written.version, VERSION);
    assert_eq!(written.memory_id, "row");
    let memory = client.get("key").await.unwrap();
    assert!(memory.found);
    assert_eq!(memory.version, Some(VERSION));
    assert_eq!(memory.value["count"].as_u64(), Some(VERSION));
    let search = SearchRequest::new("preferences").top_k(3);
    let hits = client.search(search).await.unwrap();
    assert_eq!(hits.results[0].similarity, 0.9);
    assert_eq!(hits.results[0].version, Some(VERSION));
    assert!(client.delete("key").await.unwrap().tombstoned);

    for op in ["set", "get", "search", "delete"] {
        let request = server.request().await;
        assert_eq!(request.line, format!("POST /v1/memory.{op} HTTP/1.1"));
        assert_eq!(request.headers["authorization"], "Bearer test-token");
        assert_eq!(request.headers["content-type"], "application/json");
        assert_eq!(request.headers["x-loom-retry-count"], "0");
        assert_eq!(request.headers["x-request-id"].len(), 36);
        assert_eq!(
            request.headers.contains_key("idempotency-key"),
            matches!(op, "set" | "delete")
        );
        assert_eq!(request.body["org"], "org");
        assert_eq!(request.body["namespace"], "ns");
        if op == "search" {
            assert_eq!(request.body["agent"], "*");
            assert!(request.body.get("user_id").is_none());
            assert!(request.body.get("session_id").is_none());
        } else {
            assert_eq!(request.body["agent"], "bot");
            assert_eq!(request.body["user_id"], "user");
            assert_eq!(request.body["session_id"], "session");
        }
        if op == "set" {
            assert_eq!(request.body["confidence"], 0.0);
            assert_eq!(request.body["ttl_seconds"], 0);
            assert_eq!(request.body["tags"], json!([]));
            assert_eq!(request.body["if_match_sha256"], "hash");
            assert!(request.body.get("memory_type").is_none());
        }
        if op == "search" {
            assert!(request.body.get("namespace_scope").is_none());
            assert_eq!(request.body["top_k"], 3);
        }
    }
}

#[tokio::test]
async fn explicit_search_filters_override_authorship_without_replacing_scope() {
    let server = Server::new(vec![response(
        200,
        json!({"results": [], "embedding_model": "embed"}),
        "",
    )]);
    let client = Client::builder("org", "ns", "writer")
        .base_url(&server.url)
        .api_key("")
        .user_id("writer-user")
        .session_id("writer-session")
        .build()
        .unwrap();
    let search = SearchRequest::new("query")
        .agent_id("reader")
        .namespace_scope("all_mine")
        .user_id("")
        .session_id("conversation");
    client.search(search).await.unwrap();
    assert_eq!(
        server.request().await.body,
        json!({
            "org": "org", "namespace": "ns", "agent": "reader", "query": "query",
            "namespace_scope": "all_mine", "user_id": "", "session_id": "conversation"
        })
    );
}

#[tokio::test]
async fn a_search_hit_carries_a_decisions_origin_confirmation_and_check_flags() {
    let server = Server::new(vec![response(
        200,
        json!({"results": [
            {"memory_key": "d1", "memory_type": "decision", "content_excerpt": "Ship on Tuesday.",
             "distance": 0.2, "similarity": 0.8, "origin": "meeting",
             "confirmation": {"state": "unconfirmed", "by": []},
             "check_flags": [{"category": "number", "text": "Tuesday", "field": "outcome",
                              "char_start": 8, "char_end": 15}]},
            {"memory_key": "f1", "memory_type": "semantic", "content_excerpt": "Deploys run Tue.",
             "distance": 0.4, "similarity": 0.6},
            {"memory_key": "d2", "memory_type": "decision", "content_excerpt": "Use 8 shards.",
             "distance": 0.5, "similarity": 0.5, "origin": "meeting",
             "confirmation": {"state": "a_state_this_build_does_not_know", "by": []},
             "check_flags": [{"category": "a_category", "text": "8", "field": "a_field",
                              "char_start": 4, "char_end": 5}]}
        ], "embedding_model": "embed"}),
        "",
    )]);
    let results = server
        .client()
        .search(SearchRequest::new("when do we ship?"))
        .await
        .unwrap()
        .results;
    let decision = &results[0];
    assert_eq!(decision.origin, "meeting");
    assert_eq!(
        decision.confirmation.as_ref().unwrap().state,
        clickhouse_loom::ConfirmationState::Unconfirmed
    );
    assert_eq!(decision.check_flags.len(), 1);
    assert_eq!(decision.check_flags[0].text, "Tuesday");
    let fact = &results[1];
    assert_eq!(fact.origin, "");
    assert!(fact.confirmation.is_none());
    assert!(fact.check_flags.is_empty());
    // A value a newer server adds reads as Unknown instead of failing the search.
    let newer = &results[2];
    assert_eq!(
        newer.confirmation.as_ref().unwrap().state,
        clickhouse_loom::ConfirmationState::Unknown
    );
    assert_eq!(
        newer.check_flags[0].category,
        clickhouse_loom::CheckFlagOutCategory::Unknown
    );
    assert_eq!(
        newer.check_flags[0].field,
        clickhouse_loom::CheckFlagOutField::Unknown
    );
}

#[tokio::test]
async fn missing_memories_and_empty_search_are_successful() {
    let server = Server::new(vec![
        response(200, json!({"found":false}), ""),
        response(200, json!({"results":[], "embedding_model": "embed"}), ""),
        response(
            200,
            json!({"found":false,"tombstoned":false,"version":VERSION}),
            "",
        ),
    ]);
    let client = server.client();
    assert!(!client.get("absent").await.unwrap().found);
    assert!(client
        .search(SearchRequest::new("absent"))
        .await
        .unwrap()
        .results
        .is_empty());
    let deleted = client.delete("absent").await.unwrap();
    assert!(!deleted.found);
    assert!(!deleted.tombstoned);
    let request = server.request().await;
    assert!(!request.headers.contains_key("authorization"));
    assert!(request.body.get("user_id").is_none());
    assert!(request.body.get("session_id").is_none());
}

#[tokio::test]
async fn values_preserve_all_supported_json_shapes() {
    let values = [
        json!(false),
        json!(0),
        json!(""),
        json!([]),
        json!({}),
        json!(1.5),
    ];
    let server = Server::new(
        values
            .iter()
            .map(|_| response(200, json!({"version":VERSION}), ""))
            .collect(),
    );
    let client = server.client();
    for value in values {
        client
            .set(SetRequest::new("key", value.clone()))
            .await
            .unwrap();
        assert_eq!(server.request().await.body["value"], value);
    }
    assert!(matches!(
        client.set(SetRequest::new("key", Value::Null)).await,
        Err(Error::Input(_))
    ));
}

fn brief() -> Value {
    json!({
        "org": "org",
        "namespace": "ns",
        "agent": "bot",
        "window_seconds": 604800,
        "computed_at": "2026-01-01T00:00:00Z",
        "sessions": 12,
        "hints": (0..4)
            .map(|n| {
                json!({"code": format!("hint-{n}"), "severity": "info", "text": format!("hint {n}")})
            })
            .collect::<Vec<_>>(),
    })
}

#[tokio::test]
async fn guide_and_mentor_ask_their_operations_for_this_identity() {
    let server = Server::new(vec![
        response(
            200,
            json!({"version": "1", "part": "skill", "text": "# Loom"}),
            "",
        ),
        response(200, brief(), ""),
        response(200, brief(), ""),
        response(200, "{}", ""),
    ]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .build()
        .unwrap();
    assert_eq!(
        client
            .guide(clickhouse_loom::MentorGuideInputPart::Skill)
            .await
            .unwrap(),
        "# Loom"
    );
    let mentor = client.mentor().await.unwrap();
    assert_eq!(mentor.hints.len(), 4);
    assert_eq!(mentor.hints[3].text, "hint 3");
    let brief = client.mentor_with_window(3600).await.unwrap();
    assert_eq!(brief.window_seconds, 604800_i64.into());
    assert_eq!(brief.hints.len(), 4);
    let guide = server.request().await;
    assert_eq!(guide.body, json!({"org": "org", "part": "skill"}));
    let default = server.request().await;
    assert_eq!(
        default.body,
        json!({"org": "org", "namespace": "ns", "agent": "bot"})
    );
    let window = server.request().await;
    assert_eq!(
        window.body,
        json!({"org": "org", "namespace": "ns", "agent": "bot", "window_seconds": 3600})
    );
    assert!(
        tokio::time::timeout(Duration::from_millis(300), server.request())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn authenticated_calls_omit_empty_namespaces_and_keep_explicit_targets() {
    let server = Server::new(
        (0..6)
            .map(|_| response(200, json!({"version": 1}), ""))
            .collect(),
    );
    let client = Client::builder("acme", "", "bot")
        .base_url(&server.url)
        .api_key("writer-token")
        .build()
        .unwrap();
    client.set(SetRequest::new("key", "fact")).await.unwrap();
    for namespace in ["", " \t ", "\u{2003}"] {
        client
            .memory_set(clickhouse_loom::MemorySetInput::new("key", "fact").namespace(namespace))
            .await
            .unwrap();
    }
    client
        .memory_set(clickhouse_loom::MemorySetInput::new("key", "fact").namespace("target"))
        .await
        .unwrap();
    client
        .memory_set(clickhouse_loom::MemorySetInput::new("key", "fact").namespace(" target "))
        .await
        .unwrap();
    for _ in 0..4 {
        let request = server.request().await;
        assert_eq!(request.headers["authorization"], "Bearer writer-token");
        assert!(!request.body.as_object().unwrap().contains_key("namespace"));
    }
    assert_eq!(server.request().await.body["namespace"], "target");
    assert_eq!(server.request().await.body["namespace"], " target ");
}

#[tokio::test]
async fn an_empty_org_and_namespace_are_left_to_the_server() {
    let server = Server::new(vec![
        response(200, json!({"found": false}), ""),
        response(200, json!({"version": 1}), ""),
        response(200, json!({"version": 1}), ""),
        response(200, "{}", ""),
        response(200, "{}", ""),
    ]);
    let client = Client::builder(" ", "", "bot")
        .base_url(&server.url)
        .api_key("")
        .build()
        .unwrap();
    client.get("key").await.unwrap();
    client.set(SetRequest::new("key", "fact")).await.unwrap();
    client
        .memory_set(
            clickhouse_loom::MemorySetInput::new("key", "fact")
                .org("mine")
                .namespace("other"),
        )
        .await
        .unwrap();
    for body in [json!({"org": "mine"}), json!({"namespace": "other"})] {
        client
            .call::<Value>("future.op", &body, clickhouse_loom::CallOptions::default())
            .await
            .unwrap();
    }
    for _ in 0..2 {
        let request = server.request().await;
        assert_eq!(request.body["org"], "");
        assert!(!request.body.as_object().unwrap().contains_key("namespace"));
    }
    let explicit = server.request().await.body;
    assert_eq!(explicit["org"], "mine");
    assert_eq!(explicit["namespace"], "other");
    assert_eq!(server.request().await.body, json!({"org": "mine"}));
    assert_eq!(
        server.request().await.body,
        json!({"org": "", "namespace": "other"})
    );
}

#[tokio::test]
async fn explicit_builder_agents_keep_their_memory_list_scope() {
    let agents = ["*", "-", " bot "];
    let server = Server::new(
        agents
            .iter()
            .map(|_| response(200, json!({"entries": [], "truncated": false}), ""))
            .collect(),
    );
    let mut sent = Vec::new();
    for agent in agents {
        let client = Client::builder("org", "ns", agent)
            .base_url(&server.url)
            .api_key("")
            .build()
            .unwrap();
        client
            .memory_list(clickhouse_loom::MemoryListInput::new())
            .await
            .unwrap();
        sent.push(server.request().await.body["agent"].clone());
    }
    assert_eq!(sent, agents.map(|agent| json!(agent)));
}

#[tokio::test]
async fn a_consumer_label_is_stamped_on_bodies_that_name_none() {
    let bodies = [
        (json!({"q": 1}), json!("crm")),
        (json!({"q": 1, "consumer": null}), json!("crm")),
        (json!({"q": 1, "consumer": ""}), json!("crm")),
        (json!({"q": 1, "consumer": " - "}), json!("crm")),
        (json!({"q": 1, "consumer": "\u{200b}"}), json!("crm")),
        (json!({"q": 1, "consumer": "\u{e000}"}), json!("crm")),
        (
            json!({"q": 1, "consumer": "\u{200b}東京"}),
            json!("\u{200b}東京"),
        ),
        (json!({"q": 1, "consumer": "own"}), json!("own")),
        (json!({"q": 1, "consumer": 7}), json!(7)),
    ];
    let server = Server::new(bodies.iter().map(|_| response(200, "{}", "")).collect());
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .consumer("  crm\u{b}\n ")
        .build()
        .unwrap();
    for (body, _) in &bodies {
        client
            .call::<Value>("future.op", body, clickhouse_loom::CallOptions::default())
            .await
            .unwrap();
    }
    for (_, expected) in bodies {
        assert_eq!(server.request().await.body["consumer"], expected);
    }

    // With no label, the body goes out as given.
    let server = Server::new(vec![response(200, "{}", "")]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .consumer(" - ")
        .build()
        .unwrap();
    client
        .call::<Value>(
            "future.op",
            &json!({"q": 1, "consumer": null}),
            clickhouse_loom::CallOptions::default(),
        )
        .await
        .unwrap();
    assert_eq!(
        server.request().await.body,
        json!({"org": "org", "namespace": "ns", "q": 1, "consumer": null})
    );
}

#[tokio::test]
async fn get_then_set_preserves_arbitrary_precision_json_integers() {
    let integers = [
        "18446744073709551615",
        "18446744073709551617",
        "-9223372036854775808",
        "-9223372036854775809",
        "123456789012345678901234567890123456789012345678901234567890",
        "-123456789012345678901234567890123456789012345678901234567890",
    ];
    let server = Server::new(
        integers
            .iter()
            .flat_map(|number| {
                [
                    response(
                        200,
                        format!(
                            r#"{{"found":true,"value":{{"id":{number},"items":[{number},{{"n":{number}}}]}}}}"#
                        ),
                        "",
                    ),
                    response(200, json!({"version": VERSION}), ""),
                ]
            })
            .collect(),
    );
    let client = server.client();
    for number in integers {
        let memory = client.get("key").await.unwrap();
        assert_eq!(memory.value["id"].to_string(), number);
        assert_eq!(memory.value["items"][0].to_string(), number);
        assert_eq!(memory.value["items"][1]["n"].to_string(), number);
        client
            .set(SetRequest::new("key", memory.value))
            .await
            .unwrap();
        assert!(server.request().await.line.contains("memory.get"));
        let written = server.request().await;
        assert!(written.line.contains("memory.set"));
        assert_eq!(written.body["value"]["id"].to_string(), number);
        assert_eq!(written.body["value"]["items"][0].to_string(), number);
        assert_eq!(written.body["value"]["items"][1]["n"].to_string(), number);
    }
}

#[tokio::test]
async fn a_merge_keeps_its_noop_and_canonical_key() {
    let server = Server::new(vec![response(
        200,
        json!({"version":0,"noop":true,"merged_into_key":"canonical"}),
        "",
    )]);
    let result = server
        .client()
        .set(SetRequest::new("key", "fact"))
        .await
        .unwrap();
    assert!(result.noop);
    assert_eq!(result.merged_into_key, "canonical");
}

#[tokio::test]
async fn api_errors_preserve_categories_and_retry_hints() {
    for category in [
        "input",
        "auth",
        "capacity",
        "dependency",
        "configuration",
        "internal",
        "future",
    ] {
        let server = Server::new(vec![response(
            429,
            json!({"detail":{"code":"RATE_LIMITED","category":category,
                "retryable":false,"message":"busy","retry_after_s":2.5,"custom":42}}),
            "Retry-After: 8\r\nX-Request-Id: request-1\r\n",
        )]);
        let client = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("")
            .pacing(false)
            .build()
            .unwrap();
        let Error::Api(error) = client.get("key").await.unwrap_err() else {
            panic!("expected API error");
        };
        assert_eq!(error.status, 429);
        assert_eq!(error.code, "RATE_LIMITED");
        assert_eq!(error.category.as_deref(), Some(category));
        assert_eq!(error.retryable, Some(false));
        assert_eq!(error.retry_after_s, Some(8.0));
        assert_eq!(error.retry_after.as_deref(), Some("8"));
        assert_eq!(error.request_id.as_deref(), Some("request-1"));
        assert_eq!(error.detail["custom"], 42);
        // A name the SDK does not know falls back to the status rule.
        let expected = if category == "future" {
            "capacity"
        } else {
            category
        };
        assert_eq!(error.category().as_str(), expected);
        assert!(!error.retryable());
        assert_eq!(error.kind(), ErrorKind::RateLimited);
    }
}

#[tokio::test]
async fn nonstandard_http_errors_keep_the_status() {
    for body in [
        "",
        "proxy unavailable",
        r#"{"detail":"denied"}"#,
        r#"{"detail":[{"type":"missing"}]}"#,
    ] {
        let server = Server::new(vec![response(503, body, "Retry-After: 3\r\n")]);
        let Error::Api(error) = server
            .client()
            .with_retry(RetryPolicy::disabled())
            .unwrap()
            .get("key")
            .await
            .unwrap_err()
        else {
            panic!("expected API error");
        };
        assert_eq!(error.status, 503);
        assert_eq!(error.code, "HTTP_ERROR");
        assert_eq!(error.category, None);
        assert_eq!(error.retryable, None);
        assert_eq!(error.retry_after_s, Some(3.0));
        assert_eq!(error.kind(), ErrorKind::BackendUnavailable);
        assert_eq!(
            (error.category(), error.retryable()),
            (ErrorCategory::Dependency, true)
        );
    }
}

#[tokio::test]
async fn unknown_error_codes_and_date_retry_headers_survive() {
    let server = Server::new(vec![response(
        409,
        json!({"detail":{"code":"FUTURE_CONFLICT","message":"conflict"}}),
        "Retry-After: Thu, 01 Jan 1970 00:00:00 GMT\r\n",
    )]);
    let Error::Api(error) = server.client().get("key").await.unwrap_err() else {
        panic!("expected API error");
    };
    assert_eq!(error.code, "FUTURE_CONFLICT");
    assert_eq!(error.retry_after_s, Some(0.0));
    assert_eq!(error.kind(), ErrorKind::PreconditionFailed);
    assert_eq!(
        (error.category(), error.retryable()),
        (ErrorCategory::Input, false)
    );
    assert!(error.retry_after.unwrap().contains("GMT"));
}

#[tokio::test]
async fn a_final_5xx_is_retryable_only_where_nothing_could_have_written() {
    for (op, idempotent) in [
        ("assistant.ask", false),
        ("future.op", false),
        ("memory.get", true),
    ] {
        for (detail, retryable) in [
            (json!({"code": "OVERLOADED"}), idempotent),
            (json!({"code": "OVERLOADED", "retryable": true}), true),
            (json!({"code": "OVERLOADED", "retryable": false}), false),
            (json!({"code": "AUTH_UNAVAILABLE"}), true),
        ] {
            let server = Server::new(vec![
                response(503, json!({"detail": detail}), ""),
                response(200, "{}", ""),
            ]);
            let client = Client::builder("org", "ns", "bot")
                .base_url(&server.url)
                .api_key("")
                .retry(RetryPolicy::disabled())
                .build()
                .unwrap();
            let failure = client
                .call::<Value>(op, &json!({}), clickhouse_loom::CallOptions::default())
                .await
                .unwrap_err();
            let error = &failure.error;
            assert_eq!(error.category(), ErrorCategory::Dependency, "{op} {detail}");
            assert_eq!(error.retryable(), retryable, "{op} {detail}");
            server.request().await;
            assert!(
                tokio::time::timeout(Duration::from_millis(300), server.request())
                    .await
                    .is_err()
            );
        }
    }
}

#[tokio::test]
async fn precondition_and_wrong_cell_answers_expose_their_details() {
    let server = Server::new(vec![
        response(
            409,
            json!({"detail": {"code": "PRECONDITION_FAILED", "message": "stale",
                "current_sha256": "live"}}),
            "",
        ),
        response(
            409,
            json!({"detail": {"code": "WRONG_CELL", "message": "elsewhere",
                "org": "acme", "cell": "eu"}}),
            "",
        ),
    ]);
    let client = server.client();
    let Error::Api(error) = client
        .set(SetRequest::new("key", json!({})).if_match_sha256("stale"))
        .await
        .unwrap_err()
    else {
        panic!("expected API error");
    };
    assert_eq!(error.kind(), ErrorKind::PreconditionFailed);
    assert_eq!(error.current_sha256(), Some("live"));
    assert_eq!(
        (error.category(), error.retryable()),
        (ErrorCategory::Input, false)
    );
    assert_eq!((error.org(), error.cell()), (None, None));
    server.request().await;

    let Error::Api(error) = client.get("key").await.unwrap_err() else {
        panic!("expected API error");
    };
    assert_eq!(error.kind(), ErrorKind::WrongCell);
    assert_eq!((error.org(), error.cell()), (Some("acme"), Some("eu")));
    assert_eq!(error.current_sha256(), None);
    server.request().await;
}

#[tokio::test]
async fn client_raises_when_coverage_missing() {
    use clickhouse_loom::CallOptions;
    // An older build serves today's row and names the field in `ignored_args`.
    let today = json!({"found": true, "value": "today's text", "ignored_args": ["known_as_of"]});
    let server = Server::new(vec![response(200, today, "")]);
    let asked = json!({"memory_key": "key", "known_as_of": "2030-01-01T00:00:00Z", "as_of": null});
    let failure = server
        .client()
        .call::<Value>("memory.get", &asked, CallOptions::default())
        .await
        .unwrap_err();
    assert!(failure.metadata.is_some());
    assert_eq!(failure.error.category(), ErrorCategory::Dependency);
    assert!(failure.error.retryable());
    match failure.error {
        Error::PastTimeNotAnswered { op, fields, .. } => {
            assert_eq!(
                (op.as_str(), fields.as_str()),
                ("memory.get", "known_as_of")
            );
        }
        other => panic!("{other}"),
    }

    // The same answer with half of a surrogate pair in its value is read for its
    // coverage block, as the decode of the answer reads it.
    let unpaired = r#"{"found": true, "value": "x \ud800 y", "ignored_args": ["known_as_of"]}"#;
    let server = Server::new(vec![response(200, unpaired, "")]);
    let failure = server
        .client()
        .call::<Value>("memory.get", &asked, CallOptions::default())
        .await
        .unwrap_err();
    assert!(
        matches!(failure.error, Error::PastTimeNotAnswered { .. }),
        "{}",
        failure.error
    );

    // search.query answers a coverage block on every request; with no clock it is today's.
    let present = json!({
        "results": [],
        "coverage": {"complete": true, "summary": "Searched memory."}
    });
    let server = Server::new(vec![response(200, &present, "")]);
    let failure = server
        .client()
        .call::<Value>(
            "search.query",
            &json!({"query": "q", "as_of": "2030-01-01T00:00:00Z"}),
            CallOptions::default(),
        )
        .await
        .unwrap_err();
    assert!(
        matches!(failure.error, Error::PastTimeNotAnswered { .. }),
        "{}",
        failure.error
    );

    let answer = json!({
        "found": false,
        "verdict": "no_recorded_assertion",
        "coverage": {"clock": "record", "complete": true}
    });
    let server = Server::new(vec![response(200, &answer, "")]);
    let asked = json!({"memory_key": "key", "version": 7});
    let served = server
        .client()
        .call::<Value>("memory.get", &asked, CallOptions::default())
        .await
        .unwrap();
    assert_eq!(served.data, answer);
}

#[tokio::test]
async fn an_older_server_that_dropped_a_sent_field_is_not_applied() {
    use clickhouse_loom::CallOptions;
    // A server a release behind names a field it does not know in `ignored_args`.
    let page = json!({"rows": [], "ignored_args": ["person_email"]});
    let server = Server::new(vec![response(200, &page, "")]);
    let asked = json!({"person_email": "ada@example.com"});
    let failure = server
        .client()
        .call::<Value>("erasure.list", &asked, CallOptions::default())
        .await
        .unwrap_err();
    assert_eq!(
        failure.metadata.as_ref().unwrap().ignored_args,
        ["person_email"]
    );
    assert_eq!(failure.error.category(), ErrorCategory::Dependency);
    assert!(failure.error.retryable());
    assert_eq!(
        failure.error.to_string(),
        "erasure.list: this server does not support person_email; it answered without it"
    );
    let Error::NotApplied {
        op, fields, stored, ..
    } = failure.error
    else {
        panic!("{}", failure.error);
    };
    assert_eq!(
        (op.as_str(), fields, stored),
        ("erasure.list", vec!["person_email".to_owned()], false)
    );
    server.request().await;

    // It stores a guarded delete unguarded and answers no `outcome`.
    let deleted =
        json!({"deleted": true, "chunks_tombstoned": 1, "ignored_args": ["expected_revision"]});
    let server = Server::new(vec![response(200, &deleted, "")]);
    let asked = json!({"source_uri": "https://example.com/a", "expected_revision": 6});
    let failure = server
        .client()
        .call::<Value>("knowledge.delete", &asked, CallOptions::default())
        .await
        .unwrap_err();
    assert!(!failure.error.retryable());
    let Error::NotApplied { fields, stored, .. } = failure.error else {
        panic!("{}", failure.error);
    };
    assert_eq!(
        (fields, stored),
        (vec!["expected_revision".to_owned()], true)
    );
}

#[tokio::test]
async fn an_applied_answer_and_an_unsent_ignored_field_are_returned() {
    use clickhouse_loom::CallOptions;
    for (op, asked, answer) in [
        (
            "erasure.list",
            json!({"person_email": "ada@example.com"}),
            json!({"rows": []}),
        ),
        (
            "erasure.list",
            json!({"status": "done"}),
            json!({"rows": [], "ignored_args": ["person_email"]}),
        ),
        (
            "knowledge.delete",
            json!({"source_uri": "https://example.com/a", "expected_revision": 6}),
            json!({"deleted": true, "chunks_tombstoned": 1, "outcome": "deleted", "revision": 7}),
        ),
    ] {
        let server = Server::new(vec![response(200, &answer, "")]);
        let served = server
            .client()
            .call::<Value>(op, &asked, CallOptions::default())
            .await
            .unwrap_or_else(|failure| panic!("{op} {asked}: {failure}"));
        assert_eq!(served.data, answer);
    }
}

#[tokio::test]
async fn op_without_coverage_does_not_raise() {
    use clickhouse_loom::CallOptions;
    // No time field: today's read carries no coverage. An operation whose answer has
    // no coverage block keeps its `as_of`.
    for (op, asked) in [
        (
            "memory.get",
            json!({"memory_key": "key", "known_as_of": null}),
        ),
        (
            "memory.search_trace",
            json!({"query": "q", "as_of": "2030-01-01T00:00:00Z"}),
        ),
    ] {
        let server = Server::new(vec![response(200, json!({"found": true}), "")]);
        let served = server
            .client()
            .call::<Value>(op, &asked, CallOptions::default())
            .await
            .unwrap();
        assert_eq!(served.data, json!({"found": true}));
    }
}

#[tokio::test]
async fn successful_but_invalid_payloads_are_protocol_errors() {
    for body in ["not json", "[]", "{}"] {
        let server = Server::new(vec![response(200, body, "")]);
        assert!(matches!(
            server.client().get("key").await,
            Err(Error::Protocol { status: 200, .. })
        ));
    }
}

#[tokio::test]
async fn base_path_is_preserved_and_redirects_are_not_followed() {
    let server = Server::new(vec![response(
        302,
        "",
        "Location: http://127.0.0.1:1/elsewhere\r\n",
    )]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(format!("{}/proxy/loom", server.url))
        .api_key("")
        .build()
        .unwrap();
    assert!(matches!(client.get("key").await, Err(Error::Api(error)) if error.status == 302));
    assert_eq!(
        server.request().await.line,
        "POST /proxy/loom/v1/memory.get HTTP/1.1"
    );
}

#[tokio::test]
async fn a_redirect_is_named_in_a_fixed_sentence_and_sent_once() {
    const SENTENCE: &str = "the server answered a redirect, which the client does not follow: \
                            set base_url to the address it redirects to";
    // A page, an error body that names a code, a category, a retry and a wait, a
    // plain detail, and nothing.
    let bodies = [
        "moved to https://other.example/x",
        r#"{"detail":{"message":"word-a","code":"RATE_LIMITED","category":"capacity","retryable":true,"retry_after_s":9}}"#,
        r#"{"detail":"word-a"}"#,
        "",
    ];
    for status in [301, 302, 303, 307, 308] {
        for body in bodies {
            // A second request would be answered 200: a resent write returns no error.
            let server = Server::new(vec![
                response(
                    status,
                    body,
                    "Location: https://other.example/x\r\nRetry-After: 7\r\nX-Request-Id: key-1\r\n",
                ),
                response(200, "{}", ""),
            ]);
            let error = match server.client().set(SetRequest::new("key", "word-b")).await {
                Err(Error::Api(error)) => error,
                other => panic!("status {status}, body {body:?}: {other:?}"),
            };
            assert_eq!(error.status, status);
            assert_eq!(error.code, "HTTP_ERROR");
            assert_eq!(error.message, SENTENCE);
            assert_eq!(error.category, None);
            assert_eq!(error.retryable, Some(false));
            assert_eq!(
                (error.category(), error.retryable()),
                (ErrorCategory::Input, false)
            );
            assert_eq!(error.retry_after_s, None);
            assert_eq!(error.retry_after, None);
            assert_eq!(error.detail, Value::Null);
            assert_eq!(error.request_id.as_deref(), Some("key-1"));
            let shown = format!("{error} {error:?}");
            for part in ["word-a", "moved", "other.example", "RATE_LIMITED"] {
                assert!(!shown.contains(part), "status {status}: {shown}");
            }
            assert_eq!(server.request().await.line, "POST /v1/memory.set HTTP/1.1");
        }
    }
}

#[tokio::test]
async fn an_answer_that_is_no_redirect_keeps_its_body() {
    for status in [300, 400] {
        let server = Server::new(vec![response(
            status,
            r#"{"detail":{"message":"word-a","code":"VALIDATION","retryable":true}}"#,
            "",
        )]);
        let error = match server.client().get("key").await {
            Err(Error::Api(error)) => error,
            other => panic!("status {status}: {other:?}"),
        };
        assert_eq!(
            (error.code.as_str(), error.message.as_str(), error.retryable),
            ("VALIDATION", "word-a", Some(true))
        );
    }
}

#[test]
fn bound_run_ids_are_validated_before_calls() {
    for run_id in ["private\nrun", "private\rrun", "private\0run"] {
        let error = Client::builder("org", "ns", "bot")
            .api_key("")
            .run_id(run_id)
            .build()
            .unwrap_err();
        assert!(matches!(error, Error::Configuration(_)));
        assert!(!format!("{error:?} {error}").contains("private"));
    }
    for run_id in ["run-123", "-", ""] {
        assert!(Client::builder("org", "ns", "bot")
            .api_key("")
            .run_id(run_id)
            .build()
            .is_ok());
    }
    assert!(Client::builder("org", "ns", "bot")
        .api_key("")
        .build()
        .is_ok());
}

#[test]
fn invalid_configuration_and_debug_never_expose_credentials() {
    for endpoint in [
        "not a url",
        "file:///etc/passwd",
        "https://user:secret@localhost",
        "http://localhost?q=secret",
        "http://localhost#secret",
    ] {
        let builder = Client::builder("org", "ns", "bot")
            .base_url(endpoint)
            .api_key("secret");
        assert!(!format!("{builder:?}").contains("secret"));
        let error = builder.build().unwrap_err();
        assert!(matches!(error, Error::Configuration(_)));
        assert!(!format!("{error:?} {error}").contains("secret"));
    }
    assert!(Client::builder("org", "ns", "bot")
        .timeout(Duration::ZERO)
        .build()
        .is_err());
    assert!(Client::builder("org", "ns", "bot")
        .api_key("secret\ninvalid")
        .build()
        .is_err());
    let client = Client::builder("org", "ns", "bot")
        .base_url("http://localhost:1")
        .api_key("secret")
        .build()
        .unwrap();
    assert!(!format!("{client:?}").contains("secret"));
}

#[tokio::test]
async fn timeout_is_a_transport_error_without_an_automatic_retry() {
    for held in ["hold", "hold-body"] {
        let server = Server::new(vec![held.into()]);
        let client = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("")
            .timeout(Duration::from_millis(50))
            .build()
            .unwrap();
        assert!(
            matches!(client.get("key").await, Err(Error::Transport(error)) if error.is_timeout())
        );
        assert_eq!(server.request().await.body["memory_key"], "key");
    }
}

#[tokio::test]
async fn environment_configuration_is_tested_in_a_private_process() {
    let server = Server::new(vec![response(200, json!({"found":false}), "")]);
    let explicit = Server::new(vec![response(200, json!({"found":false}), "")]);
    let result = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "environment_child"])
        .env("LOOM_RUST_ENV_TEST", "1")
        .env("LOOM_BASE_URL", &server.url)
        .env("LOOM_API_KEY", "environment-token")
        .env("LOOM_RUST_EXPLICIT_URL", &explicit.url)
        .output()
        .await
        .unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stdout)
    );
    assert_eq!(
        server.request().await.headers["authorization"],
        "Bearer environment-token"
    );
    assert_eq!(
        explicit.request().await.headers["authorization"],
        "Bearer environment-token"
    );
}

#[tokio::test]
async fn environment_child() {
    if std::env::var("LOOM_RUST_ENV_TEST").as_deref() != Ok("1") {
        return;
    }
    let client = Client::builder("org", "ns", "bot").build().unwrap();
    assert!(!client.get("key").await.unwrap().found);
    let explicit = Client::builder("org", "ns", "bot")
        .base_url(std::env::var("LOOM_RUST_EXPLICIT_URL").unwrap())
        .api_key("")
        .build()
        .unwrap();
    assert!(!explicit.get("key").await.unwrap().found);
}

#[tokio::test]
async fn cloned_clients_issue_concurrent_requests() {
    fn assert_send_sync<T: Send + Sync>() {}
    assert_send_sync::<Client>();
    let server = Server::new(vec![
        "pair".into(),
        response(200, json!({"found":false}), ""),
    ]);
    let client = server.client();
    let cloned = client.clone();
    let first = tokio::spawn(async move { client.get("first").await });
    let second = tokio::spawn(async move { cloned.get("second").await });
    let results = tokio::time::timeout(Duration::from_secs(2), async {
        (
            first.await.unwrap().unwrap(),
            second.await.unwrap().unwrap(),
        )
    })
    .await
    .expect("both requests must arrive before either response is sent");
    assert!(!results.0.found && !results.1.found);
    let mut keys = vec![
        server.request().await.body["memory_key"]
            .as_str()
            .unwrap()
            .to_owned(),
        server.request().await.body["memory_key"]
            .as_str()
            .unwrap()
            .to_owned(),
    ];
    keys.sort();
    assert_eq!(keys, ["first", "second"]);
}

#[tokio::test]
async fn cancelling_a_write_does_not_resend_it() {
    let server = Server::new(vec![
        "hold".into(),
        response(200, json!({"found":false}), ""),
        response(200, json!({"found":false}), ""),
    ]);
    let client = server.client();
    let cloned = client.clone();
    let task = tokio::spawn(async move { cloned.set(SetRequest::new("cancelled", "fact")).await });
    assert_eq!(server.request().await.body["memory_key"], "cancelled");
    task.abort();
    assert!(task.await.unwrap_err().is_cancelled());
    assert!(!client.get("probe").await.unwrap().found);
    assert_eq!(server.request().await.body["memory_key"], "probe");
    assert!(
        tokio::time::timeout(Duration::from_millis(300), server.request())
            .await
            .is_err()
    );
}
