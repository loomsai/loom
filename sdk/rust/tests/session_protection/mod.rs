use std::sync::atomic::AtomicUsize;

use super::*;
use clickhouse_loom::{
    CallFailure, CallOptions, RouteRequest, SessionProtectionState, SessionProtectionStore,
};

type StoreError = Box<dyn std::error::Error + Send + Sync>;

/// An application store of atomics, with switches for each way a store fails.
#[derive(Default)]
pub(super) struct TestStore {
    protected: AtomicBool,
    reads: AtomicUsize,
    marks: AtomicUsize,
    pub(super) fail_read: AtomicBool,
    pub(super) fail_mark: AtomicBool,
    /// `mark` answers `Ok` and stores nothing.
    pub(super) drop_mark: AtomicBool,
    pub(super) panic_mark: AtomicBool,
}

impl TestStore {
    pub(super) fn clean() -> Arc<Self> {
        Arc::default()
    }

    pub(super) fn already_protected() -> Arc<Self> {
        let store = Self::clean();
        store.protected.store(true, Ordering::SeqCst);
        store
    }

    pub(super) fn is_protected(&self) -> bool {
        self.protected.load(Ordering::SeqCst)
    }

    pub(super) fn reads(&self) -> usize {
        self.reads.load(Ordering::SeqCst)
    }

    pub(super) fn marks(&self) -> usize {
        self.marks.load(Ordering::SeqCst)
    }
}

impl SessionProtectionStore for TestStore {
    fn read(&self) -> Result<SessionProtectionState, StoreError> {
        self.reads.fetch_add(1, Ordering::SeqCst);
        if self.fail_read.load(Ordering::SeqCst) {
            return Err("the state file is unreadable".into());
        }
        Ok(if self.is_protected() {
            SessionProtectionState::Protected
        } else {
            SessionProtectionState::Clean
        })
    }

    fn mark(&self) -> Result<(), StoreError> {
        self.marks.fetch_add(1, Ordering::SeqCst);
        if self.panic_mark.load(Ordering::SeqCst) {
            panic!("the store panicked");
        }
        if self.fail_mark.load(Ordering::SeqCst) {
            return Err("the state file is read-only".into());
        }
        if !self.drop_mark.load(Ordering::SeqCst) {
            self.protected.store(true, Ordering::SeqCst);
        }
        Ok(())
    }
}

/// A client over `store`, with or without the declaration.
pub(super) fn protected_client(server: &Server, store: &Arc<TestStore>, declare: bool) -> Client {
    Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .session_protection(store.clone())
        .declare_session_protection(declare)
        .build()
        .unwrap()
}

/// The values of every declaration header line of one request.
fn declarations(request: &Request) -> Vec<&str> {
    request
        .header_lines
        .iter()
        .filter(|(name, _)| name == "x-loom-session-protection")
        .map(|(_, value)| value.as_str())
        .collect()
}

async fn no_request_arrived(server: &Server) -> bool {
    server.requests.lock().await.try_recv().is_err()
}

/// Wait for a mark the client handed to the blocking pool when an answer was dropped.
pub(super) async fn until_marked(store: &TestStore) {
    let marked = async {
        while !store.is_protected() {
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
    };
    tokio::time::timeout(Duration::from_secs(3), marked)
        .await
        .expect("the store was not marked");
}

/// Drop `call` once `head_written` says the response head is on the wire and the
/// body is still to come.
pub(super) async fn drop_after_head<T>(
    call: impl std::future::Future<Output = T>,
    head_written: impl std::future::Future,
) {
    let mut call = std::pin::pin!(call);
    tokio::select! {
        _ = &mut call => panic!("the body never arrives"),
        _ = head_written => {}
    }
    // Long enough for the client to read the head on a busy machine.
    let pending = tokio::time::timeout(Duration::from_millis(500), &mut call).await;
    assert!(pending.is_err(), "the body never arrives");
}

fn found() -> String {
    response(200, json!({"found": true, "value": "v"}), "")
}

pub(super) fn written() -> String {
    response(200, json!({"version": VERSION, "memory_id": "row"}), "")
}

fn stream_of(events: &[Value]) -> String {
    let mut body = String::new();
    for event in events {
        body.push_str(&format!("data: {event}\n\n"));
    }
    body.push_str("data: [DONE]\n\n");
    response(200, body, "Content-Type: text/event-stream\r\n")
}

fn chunk(text: &str) -> Value {
    json!({"object": "chat.completion.chunk", "id": "run-1", "model": "model",
        "choices": [{"delta": {"content": text}}]})
}

fn upload_answer() -> Value {
    json!({"upload_id": "up", "namespace": "ns", "sha256": "digest", "size": 3,
        "filename": "a.txt", "format": "text", "expires_at": ""})
}

fn busy(mirrored: bool) -> String {
    let mut body = json!({"detail": {"code": "UNAVAILABLE", "message": "busy"}});
    if mirrored {
        body["mirrored"] = json!(true);
    }
    response(503, body, "")
}

/// One answer for each request `every_route` sends, in order.
fn route_answers() -> Vec<String> {
    vec![
        found(),
        response(201, upload_answer(), ""),
        response(200, "abc", ""),
        response(200, json!({"subject": "s"}), ""),
        stream_of(&[chunk("answer")]),
        found(),
        found(),
        busy(false),
        found(),
    ]
}

/// An op call, both file routes, a raw route, the assistant stream, a `with_retry`
/// clone, a `with_automatic_capture` clone and a call that is sent twice.
async fn every_route(client: &Client) {
    client.get("key").await.unwrap();
    client
        .knowledge_upload(b"abc".to_vec(), "a.txt")
        .await
        .unwrap();
    client.knowledge_download("repo://a.txt").await.unwrap();
    let _: Value = client
        .request_json(RouteRequest::get("/v1/whoami"))
        .await
        .unwrap();
    client.assistant().ask("question").await.unwrap();
    let clone = client.with_retry(RetryPolicy::default()).unwrap();
    clone.get("key").await.unwrap();
    client.with_automatic_capture().get("key").await.unwrap();
    client.get("key").await.unwrap();
}

#[tokio::test]
async fn a_declared_client_sends_one_header_on_every_route() {
    let answers = route_answers();
    let sent = answers.len();
    let server = Server::new(answers);
    let store = TestStore::clean();
    every_route(&protected_client(&server, &store, true)).await;
    for index in 0..sent {
        let request = server.request().await;
        assert_eq!(declarations(&request), ["v1"], "{index}: {}", request.line);
    }
}

#[tokio::test]
async fn a_store_alone_and_a_plain_client_send_no_header() {
    let store = TestStore::clean();
    for with_store in [true, false] {
        let answers = route_answers();
        let sent = answers.len();
        let server = Server::new(answers);
        let client = if with_store {
            protected_client(&server, &store, false)
        } else {
            server.client()
        };
        every_route(&client).await;
        for index in 0..sent {
            let request = server.request().await;
            assert!(
                declarations(&request).is_empty(),
                "{index}: {}",
                request.line
            );
        }
    }
}

#[tokio::test]
async fn a_declaration_without_a_store_fails_the_build() {
    let builder = || Client::builder("org", "ns", "bot").api_key("");
    let error = builder()
        .declare_session_protection(true)
        .build()
        .unwrap_err();
    assert!(
        matches!(&error, Error::Configuration(text)
            if text == "declare_session_protection needs a session_protection store"),
        "{error}"
    );
    builder().declare_session_protection(false).build().unwrap();
    let held = builder()
        .session_protection(TestStore::clean())
        .declare_session_protection(true);
    // The closure compiles only while a builder that holds a store is unwind-safe.
    let held = std::panic::catch_unwind(move || held.consumer("panic-boundary")).unwrap();
    held.build().unwrap();
}

#[tokio::test]
async fn a_mirrored_answer_marks_the_store_before_it_is_returned() {
    let server = Server::new(vec![response(
        200,
        json!({"mirrored": true, "found": true, "value": "v"}),
        "",
    )]);
    let store = TestStore::clean();
    let memory = protected_client(&server, &store, true)
        .get("key")
        .await
        .unwrap();
    assert!(memory.found);
    assert_eq!((store.marks(), store.reads()), (1, 1));
    assert!(store.is_protected());
}

#[tokio::test]
async fn a_mirrored_answer_is_withheld_when_the_mark_does_not_hold() {
    for case in ["fails", "is not stored", "panics"] {
        let server = Server::new(vec![
            response(
                200,
                json!({"mirrored": true, "found": true, "value": "private-text"}),
                "",
            ),
            routes::unused_response(),
        ]);
        let store = TestStore::clean();
        match case {
            "fails" => &store.fail_mark,
            "is not stored" => &store.drop_mark,
            _ => &store.panic_mark,
        }
        .store(true, Ordering::SeqCst);
        let client = protected_client(&server, &store, true);
        let failure: CallFailure = client
            .get_with_options("key", CallOptions::default())
            .await
            .unwrap_err();
        assert!(
            matches!(failure.error, Error::SessionProtectionUnavailable),
            "{case}: {failure}"
        );
        assert_eq!(
            failure.metadata.as_ref().unwrap().status,
            Some(200),
            "{case}"
        );
        let printed = format!("{failure} {failure:?}");
        assert!(!printed.contains("private-text"), "{case}: {printed}");
        assert!(!store.is_protected(), "{case}");
        server.request().await;
        // The latch holds although the store still reads clean.
        let refused = client
            .with_automatic_capture()
            .set(SetRequest::new("key", "fact"))
            .await
            .unwrap_err();
        assert!(
            matches!(refused, Error::AutomaticCaptureSuppressed),
            "{case}: {refused}"
        );
        assert!(no_request_arrived(&server).await, "{case}");
    }
}

#[tokio::test]
async fn a_mirrored_refusal_marks_before_the_retry() {
    let (server, release) = Server::with_response_gate(vec![busy(true), found()], 1);
    let store = TestStore::clean();
    let client = protected_client(&server, &store, true);
    let call = tokio::spawn(async move { client.get("key").await });
    server.request().await;
    server.request().await;
    // The resend is on the wire and unanswered: the first answer's mark is stored.
    assert!(store.is_protected());
    assert_eq!(store.marks(), 1);
    release.send(()).unwrap();
    assert!(call.await.unwrap().unwrap().found);
}

#[tokio::test]
async fn answers_that_cannot_be_checked_are_withheld_and_protect() {
    let cut_off =
        "HTTP/1.1 200 Test\r\nContent-Length: 64\r\nConnection: close\r\n\r\n{\"found\": true, \"value\": \"private-text\"";
    for (case, answer) in [
        ("a page", response(502, "<html>private-text</html>", "")),
        ("an array", response(200, json!(["private-text"]), "")),
        ("a string", response(200, json!("private-text"), "")),
        ("an empty body", response(200, "", "")),
        ("a body cut off", cut_off.to_owned()),
        (
            "a mark that is not a Boolean",
            response(
                200,
                json!({"mirrored": "true", "value": "private-text"}),
                "",
            ),
        ),
    ] {
        let server = Server::new(vec![answer, routes::unused_response()]);
        let store = TestStore::clean();
        let failure = protected_client(&server, &store, true)
            .get_with_options("key", CallOptions::default())
            .await
            .unwrap_err();
        assert!(
            matches!(failure.error, Error::SessionProtectionUnavailable),
            "{case}: {failure}"
        );
        assert_eq!(failure.metadata.as_ref().unwrap().attempts, 1, "{case}");
        let printed = format!("{failure} {failure:?}");
        assert!(!printed.contains("private-text"), "{case}: {printed}");
        assert!(store.is_protected(), "{case}");
        assert_eq!(store.marks(), 1, "{case}");
        server.request().await;
        assert!(no_request_arrived(&server).await, "{case}");
    }

    // A status that carries no body is not an answer to check.
    let store = TestStore::clean();
    for with_store in [true, false] {
        let server = Server::new(vec![response(204, "", "")]);
        let client = if with_store {
            protected_client(&server, &store, true)
        } else {
            server.client()
        };
        let error = client.get("key").await.unwrap_err();
        assert!(
            matches!(error, Error::Protocol { status: 204, .. }),
            "{error}"
        );
    }
    assert_eq!((store.marks(), store.reads()), (0, 0));
}

#[tokio::test]
async fn clean_answers_never_call_the_store() {
    let server = Server::new(vec![
        found(),
        response(200, json!({"mirrored": false, "found": false}), ""),
        written(),
        response(404, json!({"detail": {"code": "RESOURCE_NOT_FOUND"}}), ""),
    ]);
    let store = TestStore::clean();
    let client = protected_client(&server, &store, true);
    assert!(client.get("key").await.unwrap().found);
    assert!(!client.get("key").await.unwrap().found);
    client.set(SetRequest::new("key", "fact")).await.unwrap();
    let error = client.get("key").await.unwrap_err();
    assert!(matches!(error, Error::Api(_)), "{error}");
    assert_eq!((store.marks(), store.reads()), (0, 0));
}

#[tokio::test]
async fn a_number_of_any_size_is_not_a_refusal() {
    let server = Server::new(vec![response(
        200,
        r#"{"found": true, "value": 1e999}"#,
        "",
    )]);
    let store = TestStore::clean();
    let memory = protected_client(&server, &store, true)
        .get("key")
        .await
        .unwrap();
    assert!(memory.found);
    assert!(memory.value.is_number());
    assert_eq!((store.marks(), store.reads()), (0, 0));
}

/// A `memory.get` answer whose arrays and objects nest `levels` deep: the answer's
/// object, then arrays in `value`.
fn nested(levels: usize) -> String {
    let arrays = levels - 1;
    let body = format!(
        "{{\"found\": true, \"value\": {}{}}}",
        "[".repeat(arrays),
        "]".repeat(arrays)
    );
    response(200, body, "")
}

/// The arrays and objects the client's decoder reads inside one another.
pub(super) const DECODER_DEPTH: usize = 127;

#[tokio::test]
async fn an_answer_nested_to_the_decoders_bound_is_returned_and_a_deeper_one_withheld() {
    let (read, deeper) = (DECODER_DEPTH, DECODER_DEPTH + 1);
    let server = Server::new(vec![
        nested(read),
        nested(deeper),
        nested(read),
        nested(deeper),
    ]);
    let store = TestStore::clean();
    let client = protected_client(&server, &store, true);
    let memory = client.get("key").await.unwrap();
    assert!(memory.found && memory.value.is_array());
    assert_eq!((store.marks(), store.reads()), (0, 0));
    let error = client.get("key").await.unwrap_err();
    assert!(
        matches!(error, Error::SessionProtectionUnavailable),
        "{error}"
    );
    assert_eq!(store.marks(), 1);

    // Without a store the client decodes to the same depth.
    let client = server.client();
    assert!(client.get("key").await.unwrap().value.is_array());
    let error = client.get("key").await.unwrap_err();
    assert!(
        matches!(error, Error::Protocol { status: 200, .. }),
        "{error}"
    );
}

#[tokio::test]
async fn an_unpaired_surrogate_escape_is_read_as_the_replacement_character() {
    let answer = || response(200, r#"{"found": true, "value": "x \ud800 y"}"#, "");
    let server = Server::new(vec![answer(), answer()]);
    let store = TestStore::clean();
    for client in [protected_client(&server, &store, true), server.client()] {
        let memory = client.get("key").await.unwrap();
        assert_eq!(memory.value, json!("x \u{fffd} y"));
    }
    assert_eq!((store.marks(), store.reads()), (0, 0));
}

#[tokio::test]
async fn an_automatic_session_content_call_is_refused_while_protected() {
    let server = Server::new(vec![written(), found(), routes::unused_response()]);
    let store = TestStore::already_protected();
    let client = protected_client(&server, &store, true);
    let error = client
        .with_automatic_capture()
        .set(SetRequest::new("key", "fact"))
        .await
        .unwrap_err();
    assert!(
        matches!(error, Error::AutomaticCaptureSuppressed),
        "{error}"
    );
    assert!(no_request_arrived(&server).await);
    // What an agent chose is sent, and so is an operation that is not session content.
    client.set(SetRequest::new("key", "fact")).await.unwrap();
    client.with_automatic_capture().get("key").await.unwrap();
    for op in ["memory.set", "memory.get"] {
        assert_eq!(
            server.request().await.line,
            format!("POST /v1/{op} HTTP/1.1")
        );
    }
    assert!(no_request_arrived(&server).await);
}

#[tokio::test]
async fn an_automatic_call_is_refused_when_the_store_cannot_be_read() {
    let server = Server::new(vec![routes::unused_response()]);
    let store = TestStore::clean();
    store.fail_read.store(true, Ordering::SeqCst);
    let client = protected_client(&server, &store, true).with_automatic_capture();
    for _ in 0..2 {
        let error = client
            .set(SetRequest::new("key", "fact"))
            .await
            .unwrap_err();
        assert!(
            matches!(error, Error::AutomaticCaptureSuppressed),
            "{error}"
        );
    }
    assert_eq!(store.reads(), 1);
    assert!(no_request_arrived(&server).await);
}

#[tokio::test]
async fn an_automatic_call_on_a_client_without_a_store_is_refused() {
    let server = Server::new(vec![routes::unused_response()]);
    let error = server
        .client()
        .with_automatic_capture()
        .set(SetRequest::new("key", "fact"))
        .await
        .unwrap_err();
    assert!(
        matches!(error, Error::SessionProtectionUnavailable),
        "{error}"
    );
    assert!(no_request_arrived(&server).await);
}

#[tokio::test]
async fn automatic_routes_and_unknown_operations_count_as_session_content() {
    let server = Server::new(vec![routes::unused_response()]);
    let store = TestStore::already_protected();
    let client = protected_client(&server, &store, true).with_automatic_capture();
    let refusals = [
        client
            .knowledge_upload(b"abc".to_vec(), "a.txt")
            .await
            .unwrap_err(),
        client.knowledge_download("repo://a.txt").await.unwrap_err(),
        client
            .request(RouteRequest::get("/v1/whoami"))
            .await
            .unwrap_err(),
        client
            .call::<Value>("future.op", &json!({}), CallOptions::default())
            .await
            .unwrap_err()
            .error,
        client
            .assistant()
            .stream("question")
            .await
            .err()
            .unwrap()
            .error,
    ];
    for (index, error) in refusals.iter().enumerate() {
        assert!(
            matches!(error, Error::AutomaticCaptureSuppressed),
            "{index}: {error}"
        );
    }
    assert!(no_request_arrived(&server).await);
}

#[tokio::test]
async fn a_mark_between_attempts_stops_the_resend() {
    let server = Server::new(vec![busy(true), routes::unused_response()]);
    let store = TestStore::clean();
    let error = protected_client(&server, &store, true)
        .with_automatic_capture()
        .set(SetRequest::new("key", "fact"))
        .await
        .unwrap_err();
    assert!(
        matches!(error, Error::AutomaticCaptureSuppressed),
        "{error}"
    );
    assert!(store.is_protected());
    server.request().await;
    assert!(no_request_arrived(&server).await);
}

#[tokio::test]
async fn clones_share_the_latch() {
    let server = Server::new(vec![
        response(200, json!({"mirrored": true, "found": true}), ""),
        routes::unused_response(),
    ]);
    let store = TestStore::clean();
    let client = protected_client(&server, &store, true);
    client.get("key").await.unwrap();
    let reads = store.reads();
    let error = client
        .with_retry(RetryPolicy::default())
        .unwrap()
        .with_automatic_capture()
        .set(SetRequest::new("key", "fact"))
        .await
        .unwrap_err();
    assert!(
        matches!(error, Error::AutomaticCaptureSuppressed),
        "{error}"
    );
    assert_eq!(store.reads(), reads);
    server.request().await;
    assert!(no_request_arrived(&server).await);
}

#[tokio::test]
async fn concurrent_calls_with_one_mirrored_answer_stop_every_later_capture() {
    let mut answers = vec![found(); 20];
    answers[7] = response(200, json!({"mirrored": true, "found": true}), "");
    answers.push(routes::unused_response());
    let server = Server::new(answers);
    let store = TestStore::clean();
    let client = protected_client(&server, &store, true);
    let calls: Vec<_> = (0..20)
        .map(|_| {
            let client = client.clone();
            tokio::spawn(async move { client.get("key").await })
        })
        .collect();
    for call in calls {
        assert!(call.await.unwrap().unwrap().found);
    }
    let error = client
        .with_automatic_capture()
        .set(SetRequest::new("key", "fact"))
        .await
        .unwrap_err();
    assert!(
        matches!(error, Error::AutomaticCaptureSuppressed),
        "{error}"
    );
    assert!(store.marks() >= 1);
    for _ in 0..20 {
        server.request().await;
    }
    assert!(no_request_arrived(&server).await);
}

#[tokio::test]
async fn route_bodies_are_observed() {
    let json_type = "Content-Type: application/json\r\n";
    let marked = json!({"mirrored": true, "value": "v"});
    let over = |answer: String| {
        let server = Server::new(vec![answer]);
        let store = TestStore::clean();
        let client = protected_client(&server, &store, true);
        (server, store, client)
    };

    // A refused upload carries the mark in its error body.
    let refusal = json!({"mirrored": true, "detail": {"code": "AUTH_INSUFFICIENT"}});
    let (_server, store, client) = over(response(403, refusal, ""));
    let error = client
        .knowledge_upload(b"abc".to_vec(), "a.txt")
        .await
        .unwrap_err();
    assert!(matches!(error, Error::Api(_)), "{error}");
    assert!(store.is_protected());

    // A served document is the file's own bytes, whatever its media type.
    let (_server, store, client) = over(response(200, "[1]", json_type));
    assert_eq!(
        client.knowledge_download("repo://a.json").await.unwrap(),
        b"[1]"
    );
    assert_eq!((store.marks(), store.reads()), (0, 0));

    // A refused download is an answer of the server, not a document.
    let (_server, store, client) = over(response(404, "<html>private-text</html>", ""));
    let error = client.knowledge_download("repo://a.txt").await.unwrap_err();
    assert!(
        matches!(error, Error::SessionProtectionUnavailable),
        "{error}"
    );
    assert!(store.is_protected());

    // A body the caller decodes as JSON is checked without a media type.
    let (_server, store, client) = over(response(200, &marked, ""));
    let value: Value = client
        .request_json(RouteRequest::get("/v1/whoami"))
        .await
        .unwrap();
    assert_eq!(value, marked);
    assert!(store.is_protected());

    // It is decoded as the check reads it: half of a surrogate pair is U+FFFD.
    let unpaired = r#"{"value": "x \ud800 y"}"#;
    let (_server, store, client) = over(response(200, unpaired, ""));
    let value: Value = client
        .request_json(RouteRequest::get("/v1/whoami"))
        .await
        .unwrap();
    assert_eq!(value["value"], json!("x \u{fffd} y"));
    assert_eq!((store.marks(), store.reads()), (0, 0));

    let (_server, store, client) = over(response(200, &marked, json_type));
    let answer = client
        .request(RouteRequest::get("/v1/whoami"))
        .await
        .unwrap();
    assert_eq!(answer.bytes, marked.to_string().into_bytes());
    assert!(store.is_protected());

    let (_server, store, client) = over(response(
        200,
        "mirrored: true",
        "Content-Type: text/plain\r\n",
    ));
    let answer = client.request(RouteRequest::get("/metrics")).await.unwrap();
    assert_eq!(answer.bytes, b"mirrored: true");
    assert_eq!((store.marks(), store.reads()), (0, 0));

    // An event stream read whole cannot be checked by event.
    let (_server, store, client) = over(stream_of(&[chunk("private-text")]));
    let error = client
        .request(RouteRequest::post("/v1/assistant/chat/completions"))
        .await
        .unwrap_err();
    assert!(
        matches!(error, Error::SessionProtectionUnavailable),
        "{error}"
    );
    assert!(store.is_protected());
}

#[tokio::test]
async fn a_terminal_401_body_is_observed() {
    for (body, withheld) in [("<html>private-text</html>", true), ("{}", false)] {
        let server = Server::new(vec![response(401, body, ""), routes::unused_response()]);
        let store = TestStore::clean();
        let client = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("fixed-key")
            .session_protection(store.clone())
            .declare_session_protection(true)
            .build()
            .unwrap();
        let error = client.get("key").await.unwrap_err();
        if withheld {
            assert!(
                matches!(error, Error::SessionProtectionUnavailable),
                "{error}"
            );
        } else {
            assert!(
                matches!(&error, Error::Api(api) if api.status == 401),
                "{error}"
            );
        }
        assert_eq!(store.is_protected(), withheld);
        server.request().await;
        assert!(no_request_arrived(&server).await);
    }
}

#[tokio::test]
async fn only_a_200_download_is_a_document() {
    let json_type = "Content-Type: application/json\r\n";
    for status in [201, 206] {
        // Another 2xx is an answer: its mark is stored before it is returned.
        let marked = json!({"mirrored": true});
        let server = Server::new(vec![response(status, &marked, json_type)]);
        let store = TestStore::clean();
        let bytes = protected_client(&server, &store, true)
            .knowledge_download("repo://a.json")
            .await
            .unwrap();
        assert_eq!(bytes, marked.to_string().into_bytes(), "{status}");
        assert!(store.is_protected(), "{status}");
        assert_eq!(store.marks(), 1, "{status}");

        // And one that is not a JSON object cannot be checked.
        let server = Server::new(vec![response(status, "private-text", "")]);
        let store = TestStore::clean();
        let error = protected_client(&server, &store, true)
            .knowledge_download("repo://a.txt")
            .await
            .unwrap_err();
        assert!(
            matches!(error, Error::SessionProtectionUnavailable),
            "{status}: {error}"
        );
        assert!(store.is_protected(), "{status}");
    }

    let server = Server::new(vec![response(200, "{\"mirrored\": true}", json_type)]);
    let store = TestStore::clean();
    let bytes = protected_client(&server, &store, true)
        .knowledge_download("repo://a.json")
        .await
        .unwrap();
    assert_eq!(bytes, b"{\"mirrored\": true}");
    assert_eq!((store.marks(), store.reads()), (0, 0));
}

#[tokio::test]
async fn a_route_body_that_does_not_arrive_whole_is_withheld_and_protects() {
    for status in [200, 503] {
        let cut_off = format!(
            "HTTP/1.1 {status} Test\r\nContent-Length: 64\r\nConnection: close\r\nContent-Type: application/json\r\n\r\n{{\"subject\": \"private-text\""
        );
        let server = Server::new(vec![cut_off, routes::unused_response()]);
        let store = TestStore::clean();
        let failure = protected_client(&server, &store, true)
            .request_with_options(RouteRequest::get("/v1/whoami"), CallOptions::default())
            .await
            .unwrap_err();
        assert!(
            matches!(failure.error, Error::SessionProtectionUnavailable),
            "{status}: {failure}"
        );
        assert_eq!(
            failure.metadata.as_ref().unwrap().status,
            Some(status),
            "{status}"
        );
        let printed = format!("{failure} {failure:?}");
        assert!(!printed.contains("private-text"), "{status}: {printed}");
        assert!(store.is_protected(), "{status}");
        assert_eq!(store.marks(), 1, "{status}");
        server.request().await;
        assert!(no_request_arrived(&server).await, "{status}");
    }
}

#[tokio::test]
async fn a_marked_401_or_429_is_stored_before_the_request_is_sent_again() {
    use clickhouse_loom::{CredentialFuture, CredentialProvider};

    struct Provider;
    impl CredentialProvider for Provider {
        fn token(&self) -> CredentialFuture<'_> {
            Box::pin(async { Ok("old".into()) })
        }
        fn refresh<'a>(&'a self, _: &'a str) -> CredentialFuture<'a> {
            Box::pin(async { Ok("new".into()) })
        }
    }
    for status in [401, 429] {
        for route in [false, true] {
            let case = format!("{status} route={route}");
            let refusal = response(
                status,
                json!({"mirrored": true, "detail": {"code": "REFUSED"}}),
                "Retry-After: 0.001\r\n",
            );
            let (server, release) = Server::with_response_gate(vec![refusal, found()], 1);
            let store = TestStore::clean();
            let client = Client::builder("org", "ns", "bot")
                .base_url(&server.url)
                .credential_provider(Provider)
                .session_protection(store.clone())
                .build()
                .unwrap();
            let call = tokio::spawn(async move {
                if route {
                    let whoami = RouteRequest::get("/v1/whoami");
                    client.request_json::<Value>(whoami).await.map(|_| ())
                } else {
                    client.get("key").await.map(|_| ())
                }
            });
            server.request().await;
            server.request().await;
            // The resend is on the wire and unanswered: the refusal's mark is stored.
            assert!(store.is_protected(), "{case}");
            assert_eq!(store.marks(), 1, "{case}");
            release.send(()).unwrap();
            call.await.unwrap().unwrap();
        }
    }
}

#[tokio::test]
async fn a_mark_between_attempts_stops_the_resend_of_a_route() {
    let paced = response(
        429,
        json!({"mirrored": true, "detail": {"code": "RATE_LIMITED"}}),
        "Retry-After: 0.001\r\nX-Request-Id: first-attempt\r\n",
    );
    let server = Server::new(vec![paced, routes::unused_response()]);
    let store = TestStore::clean();
    let failure = protected_client(&server, &store, true)
        .with_automatic_capture()
        .request_with_options(RouteRequest::get("/v1/whoami"), CallOptions::default())
        .await
        .unwrap_err();
    assert!(
        matches!(failure.error, Error::AutomaticCaptureSuppressed),
        "{failure}"
    );
    let metadata = failure.metadata.unwrap();
    assert_eq!(
        (metadata.request_id.as_str(), metadata.status),
        ("first-attempt", Some(429))
    );
    assert!(store.is_protected());
    server.request().await;
    assert!(no_request_arrived(&server).await);
}

#[tokio::test]
async fn a_refused_resend_carries_the_metadata_of_the_attempt_that_was_sent() {
    let busy = response(
        503,
        json!({"mirrored": true, "detail": {"code": "UNAVAILABLE", "message": "busy"}}),
        "X-Request-Id: first-attempt\r\n",
    );
    let server = Server::new(vec![busy, routes::unused_response()]);
    let store = TestStore::clean();
    let failure = protected_client(&server, &store, true)
        .with_automatic_capture()
        .set_with_options(SetRequest::new("key", "fact"), CallOptions::default())
        .await
        .unwrap_err();
    assert!(
        matches!(failure.error, Error::AutomaticCaptureSuppressed),
        "{failure}"
    );
    let metadata = failure.metadata.expect("the attempt that was sent");
    assert_eq!(metadata.request_id, "first-attempt");
    assert_eq!((metadata.status, metadata.attempts), (Some(503), 1));
    server.request().await;
    assert!(no_request_arrived(&server).await);

    // Nothing was sent: there is no attempt to describe.
    let server = Server::new(vec![routes::unused_response()]);
    let store = TestStore::already_protected();
    let failure = protected_client(&server, &store, true)
        .with_automatic_capture()
        .set_with_options(SetRequest::new("key", "fact"), CallOptions::default())
        .await
        .unwrap_err();
    assert!(failure.metadata.is_none());
    assert!(no_request_arrived(&server).await);
}

#[tokio::test]
async fn the_file_ingest_helpers_wrap_a_refusal() {
    let server = Server::new(vec![routes::unused_response()]);
    let store = TestStore::already_protected();
    let client = protected_client(&server, &store, true).with_automatic_capture();
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("notes.txt");
    std::fs::write(&path, b"abc").unwrap();
    let error = client.knowledge_start_file_ingest(&path).await.unwrap_err();
    assert!(
        matches!(&error, Error::Ingest { source, .. }
            if matches!(**source, Error::AutomaticCaptureSuppressed)),
        "{error}"
    );
    assert_eq!(error.category(), ErrorCategory::Input);
    assert!(!error.retryable());
    assert!(no_request_arrived(&server).await);
}

#[tokio::test]
async fn a_call_dropped_after_its_head_arrived_marks_the_store() {
    for route in [false, true] {
        let server = Server::new(vec!["hold-body".into()]);
        let store = TestStore::clean();
        let client = protected_client(&server, &store, true);
        if route {
            let call = client.request(RouteRequest::get("/v1/whoami"));
            drop_after_head(call, server.request()).await;
        } else {
            drop_after_head(client.get("key"), server.request()).await;
        }
        // The latch is set at the drop, so the store is not read to refuse.
        let error = client
            .with_automatic_capture()
            .set(SetRequest::new("key", "fact"))
            .await
            .unwrap_err();
        assert!(
            matches!(error, Error::AutomaticCaptureSuppressed),
            "route={route}: {error}"
        );
        assert_eq!(store.reads(), 0, "route={route}");
        until_marked(&store).await;
        assert_eq!(store.marks(), 1, "route={route}");
    }
}

/// An answer that was checked, and one that was refused, marks nothing when the call
/// that read it ends. The blocking pool has one thread, so the probe task runs after
/// any mark handed to the pool before it.
#[test]
fn an_answer_that_was_checked_or_refused_marks_no_second_time() {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .max_blocking_threads(1)
        .build()
        .unwrap();
    runtime.block_on(async {
        let settled = || async { tokio::task::spawn_blocking(|| ()).await.unwrap() };
        let server = Server::new(vec![
            stream_of(&[chunk("answer")]),
            found(),
            response(200, "abc", "Content-Type: text/plain\r\n"),
            written(),
            stream_of(&[json!({"mirrored": true}), chunk("answer")]),
            response(200, json!(["private-text"]), ""),
        ]);
        let store = TestStore::clean();
        let client = protected_client(&server, &store, true);

        // A stream read to its end, a clean answer and a clean route answer.
        client.assistant().ask("question").await.unwrap();
        client.get("key").await.unwrap();
        client.request(RouteRequest::get("/metrics")).await.unwrap();
        settled().await;
        assert_eq!((store.marks(), store.reads()), (0, 0));
        // The latch is clear: a send of the application's own goes out.
        client
            .with_automatic_capture()
            .set(SetRequest::new("key", "fact"))
            .await
            .unwrap();

        // A flagged stream read to its end marks for its first event only.
        assert!(client.assistant().ask("question").await.unwrap().mirrored);
        settled().await;
        assert_eq!(store.marks(), 1);

        // A refused answer marks once.
        let error = client.get("key").await.unwrap_err();
        assert!(
            matches!(error, Error::SessionProtectionUnavailable),
            "{error}"
        );
        settled().await;
        assert_eq!(store.marks(), 2);
    });
}

#[cfg(feature = "blocking")]
#[test]
fn the_blocking_client_declares_marks_and_refuses() {
    use clickhouse_loom::blocking;

    let server = Server::new(vec![
        response(200, json!({"mirrored": true, "found": true}), ""),
        routes::unused_response(),
    ]);
    let store = TestStore::clean();
    let client = blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .session_protection(store.clone())
        .declare_session_protection(true)
        .build()
        .unwrap();
    assert!(client.get("key").unwrap().found);
    assert!(store.is_protected());
    // A blocking call refuses a Tokio runtime thread, so the fixture is read on its own.
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let request = runtime.block_on(server.request());
    assert_eq!(declarations(&request), ["v1"]);
    let error = client
        .with_automatic_capture()
        .set(SetRequest::new("key", "fact"))
        .unwrap_err();
    assert!(
        matches!(error, Error::AutomaticCaptureSuppressed),
        "{error}"
    );
    assert!(runtime.block_on(no_request_arrived(&server)));

    let error = blocking::Client::builder("org", "ns", "bot")
        .api_key("")
        .declare_session_protection(true)
        .build()
        .unwrap_err();
    assert!(
        matches!(&error, Error::Configuration(text)
            if text == "declare_session_protection needs a session_protection store"),
        "{error}"
    );
}
