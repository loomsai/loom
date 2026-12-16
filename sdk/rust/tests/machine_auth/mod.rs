use super::*;
use clickhouse_loom::{CallOptions, CredentialProvider, MachineLogin, RouteRequest};

mod subprocess;

fn tokens(token: &str, life: f64) -> String {
    response(200, json!({"access_token":token, "expires_in":life}), "")
}

fn ok() -> String {
    response(200, json!({"found":false,"version":VERSION}), "")
}

fn login(server: &Server) -> MachineLogin {
    MachineLogin::from_token(&server.url, "build-agent", "job-proof").unwrap()
}

fn client(server: &Server) -> Client {
    Client::builder("org", "ns", "bot")
        .credential_provider(login(server))
        .build()
        .unwrap()
}

fn form(request: &Request) -> HashMap<String, String> {
    reqwest::Url::parse(&format!(
        "http://form.example/?{}",
        std::str::from_utf8(&request.raw).unwrap()
    ))
    .unwrap()
    .query_pairs()
    .map(|(key, value)| (key.into_owned(), value.into_owned()))
    .collect()
}

fn assert_exchange(request: &Request, proof: &str) {
    assert_eq!(request.line, "POST /oauth/token HTTP/1.1");
    assert!(!request.headers.contains_key("authorization"));
    assert_eq!(
        request.headers["content-type"],
        "application/x-www-form-urlencoded"
    );
    assert_eq!(
        form(request),
        HashMap::from([
            (
                "grant_type".into(),
                "urn:ietf:params:oauth:grant-type:token-exchange".into()
            ),
            ("client_id".into(), "build-agent".into()),
            ("subject_token".into(), proof.into()),
            (
                "subject_token_type".into(),
                "urn:ietf:params:oauth:token-type:jwt".into()
            ),
        ])
    );
}

#[tokio::test]
async fn exchanges_once_and_reuses_for_operations_and_routes() {
    let server = Server::new(vec![
        tokens("loom-token", 3600.0),
        ok(),
        response(200, "bytes", ""),
    ]);
    let client = client(&server);
    assert!(!client.get("key").await.unwrap().found);
    assert_eq!(
        client
            .request(RouteRequest::get("/data"))
            .await
            .unwrap()
            .bytes,
        b"bytes"
    );
    assert_exchange(&server.request().await, "job-proof");
    for path in ["/v1/memory.get", "/data"] {
        let request = server.request().await;
        assert!(request.line.contains(path));
        assert_eq!(request.headers["authorization"], "Bearer loom-token");
    }
}

#[tokio::test]
async fn file_proof_rotates_without_writing_credentials() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("proof");
    std::fs::write(&path, " proof+one/& \n").unwrap();
    let server = Server::new(vec![tokens("one", 3600.0), tokens("two", 3600.0)]);
    let login = MachineLogin::from_token_file(&server.url, "build-agent", &path).unwrap();
    assert_eq!(login.token().await.unwrap(), "one");
    std::fs::write(&path, "proof-two").unwrap();
    assert_eq!(login.refresh("one").await.unwrap(), "two");
    assert_exchange(&server.request().await, "proof+one/&");
    assert_exchange(&server.request().await, "proof-two");
    assert_eq!(std::fs::read_to_string(&path).unwrap(), "proof-two");
    assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1);
}

#[tokio::test]
async fn oversized_padded_file_is_rejected_before_exchange_and_recovers_after_rotation() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("proof");
    let mut proof = b"short-proof".to_vec();
    proof.resize(1024 * 1024 + 1, b' ');
    proof.extend_from_slice(b"trailing-proof");
    std::fs::write(&path, proof).unwrap();
    let server = Server::new(vec![tokens("loom-token", 3600.0)]);
    let login = MachineLogin::from_token_file(&server.url, "build-agent", &path).unwrap();
    let error = login.token().await.unwrap_err();
    assert!(!error.retryable());
    assert!(error.to_string().contains("too large"));
    assert!(server.requests.lock().await.try_recv().is_err());
    std::fs::write(&path, "rotated-proof").unwrap();
    assert_eq!(login.token().await.unwrap(), "loom-token");
    assert_exchange(&server.request().await, "rotated-proof");
}

#[tokio::test]
async fn github_gets_fresh_proofs_and_preserves_query() {
    let issuer = Server::new(vec![
        response(200, json!({"value":"proof-one"}), ""),
        response(200, json!({"value":"proof-two"}), ""),
    ]);
    let server = Server::new(vec![tokens("one", 3600.0), tokens("two", 3600.0)]);
    let login = MachineLogin::github_actions(
        &server.url,
        "build-agent",
        format!("{}/oidc?api-version=2&audience=old&keep=a%2Bb", issuer.url),
        "runner-secret",
        "loom audience/+",
    )
    .unwrap();
    assert_eq!(login.token().await.unwrap(), "one");
    assert_eq!(login.refresh("one").await.unwrap(), "two");
    for proof in ["proof-one", "proof-two"] {
        let request = issuer.request().await;
        let url = reqwest::Url::parse(&format!(
            "{}{}",
            issuer.url,
            request.line.split(' ').nth(1).unwrap()
        ))
        .unwrap();
        let query: Vec<_> = url.query_pairs().collect();
        assert!(query.contains(&("api-version".into(), "2".into())));
        assert!(query.contains(&("keep".into(), "a+b".into())));
        assert_eq!(query.iter().filter(|(key, _)| key == "audience").count(), 1);
        assert!(query.contains(&("audience".into(), "loom audience/+".into())));
        assert_eq!(request.headers["authorization"], "Bearer runner-secret");
        assert_exchange(&server.request().await, proof);
    }
}

#[tokio::test]
async fn concurrent_first_acquisition_and_stale_rejections_share_token() {
    let server = Server::new(vec![
        format!("delayed:{}", tokens("one", 3600.0)),
        tokens("two", 3600.0),
    ]);
    let login = Arc::new(login(&server));
    let mut callers = Vec::new();
    for _ in 0..16 {
        let login = login.clone();
        callers.push(tokio::spawn(async move { login.token().await }));
    }
    for caller in callers {
        assert_eq!(caller.await.unwrap().unwrap(), "one");
    }
    let mut callers = Vec::new();
    for _ in 0..16 {
        let login = login.clone();
        callers.push(tokio::spawn(async move { login.refresh("one").await }));
    }
    for caller in callers {
        assert_eq!(caller.await.unwrap().unwrap(), "two");
    }
    assert_exchange(&server.request().await, "job-proof");
    assert_exchange(&server.request().await, "job-proof");
}

#[tokio::test]
async fn operation_401_replaces_once_and_keeps_write_key_and_body() {
    let server = Server::new(vec![
        tokens("one", 3600.0),
        response(401, "{}", ""),
        tokens("two", 3600.0),
        ok(),
    ]);
    client(&server)
        .call::<Value>(
            "memory.set",
            &SetRequest::new("key", "value"),
            CallOptions::default()
                .request_id("logical")
                .idempotency_key("write"),
        )
        .await
        .unwrap();
    server.request().await;
    let first = server.request().await;
    server.request().await;
    let second = server.request().await;
    assert_eq!(first.headers["authorization"], "Bearer one");
    assert_eq!(second.headers["authorization"], "Bearer two");
    assert_eq!(
        first.headers["idempotency-key"],
        second.headers["idempotency-key"]
    );
    assert_eq!(
        first.headers["x-request-id"],
        second.headers["x-request-id"]
    );
    assert_eq!(first.raw, second.raw);
}

#[tokio::test]
async fn second_401_and_403_do_not_exchange_again() {
    for status in [401, 403] {
        let responses = if status == 401 {
            vec![
                tokens("one", 3600.0),
                response(401, "{}", ""),
                tokens("two", 3600.0),
                response(401, "{}", ""),
            ]
        } else {
            vec![tokens("one", 3600.0), response(403, "{}", "")]
        };
        let server = Server::new(responses);
        let error = client(&server).get("key").await.unwrap_err();
        assert!(matches!(error, Error::Api(_)));
        let expected = if status == 401 { 4 } else { 2 };
        for _ in 0..expected {
            server.request().await;
        }
        assert!(server.requests.lock().await.try_recv().is_err());
    }
}

#[tokio::test]
async fn proactive_failure_keeps_live_token_but_expired_and_rejected_fail() {
    let server = Server::new(vec![
        tokens("one", 0.4),
        response(503, "{}", ""),
        response(503, "{}", ""),
        response(503, "{}", ""),
    ]);
    let login = login(&server);
    assert_eq!(login.token().await.unwrap(), "one");
    tokio::time::sleep(Duration::from_millis(220)).await;
    assert_eq!(login.token().await.unwrap(), "one");
    assert_eq!(
        login.token().await.unwrap(),
        "one",
        "failed renewal defers retries"
    );
    tokio::time::sleep(Duration::from_millis(220)).await;
    assert!(login.token().await.unwrap_err().retryable());
    assert!(login.refresh("one").await.unwrap_err().retryable());
    for _ in 0..4 {
        server.request().await;
    }

    let server = Server::new(vec![
        tokens("one", 3600.0),
        response(400, "secret", ""),
        response(503, "{}", ""),
    ]);
    let login = self::login(&server);
    assert_eq!(login.token().await.unwrap(), "one");
    assert!(!login.refresh("one").await.unwrap_err().retryable());
    assert!(
        login.token().await.unwrap_err().retryable(),
        "a failed replacement must not resurrect a rejected token"
    );
}

#[tokio::test]
async fn short_lifetime_renews_halfway_without_waiting_for_expiry() {
    let server = Server::new(vec![tokens("one", 0.4), tokens("two", 3600.0)]);
    let login = login(&server);
    assert_eq!(login.token().await.unwrap(), "one");
    tokio::time::sleep(Duration::from_millis(220)).await;
    assert_eq!(login.token().await.unwrap(), "two");
}

#[tokio::test]
async fn delayed_exchange_does_not_keep_expired_token_on_renewal_failure() {
    let (server, release) =
        Server::with_response_gate(vec![tokens("one", 2.0), response(503, "{}", "")], 0);
    let login = login(&server);
    let first = login.clone();
    let job = tokio::spawn(async move { first.token().await });
    assert_exchange(&server.request().await, "job-proof");
    let issued = Instant::now();
    tokio::time::sleep(Duration::from_secs(1)).await;
    release.send(()).unwrap();
    assert_eq!(job.await.unwrap().unwrap(), "one");

    tokio::time::sleep_until(tokio::time::Instant::from_std(
        issued + Duration::from_millis(2200),
    ))
    .await;
    assert!(
        login.token().await.unwrap_err().retryable(),
        "response delay must not extend the token's expiry"
    );
    assert_exchange(&server.request().await, "job-proof");
}

#[tokio::test]
async fn delayed_exchange_renews_from_remaining_lifetime_and_keeps_live_fallback() {
    let (server, release) =
        Server::with_response_gate(vec![tokens("one", 2.0), response(503, "{}", "")], 0);
    let login = login(&server);
    let first = login.clone();
    let job = tokio::spawn(async move { first.token().await });
    assert_exchange(&server.request().await, "job-proof");
    let issued = Instant::now();
    tokio::time::sleep(Duration::from_secs(1)).await;
    release.send(()).unwrap();
    assert_eq!(job.await.unwrap().unwrap(), "one");

    tokio::time::sleep_until(tokio::time::Instant::from_std(
        issued + Duration::from_millis(1600),
    ))
    .await;
    assert_eq!(login.token().await.unwrap(), "one");
    assert_exchange(
        &tokio::time::timeout(Duration::from_secs(1), server.request())
            .await
            .expect("renew halfway through the remaining lifetime"),
        "job-proof",
    );
    assert_eq!(login.token().await.unwrap(), "one");
    assert!(server.requests.lock().await.try_recv().is_err());
}

#[tokio::test]
async fn exchange_response_expired_in_transit_is_retryable_and_not_cached() {
    let (server, release) =
        Server::with_response_gate(vec![tokens("expired", 0.1), tokens("fresh", 3600.0)], 0);
    let login = login(&server);
    let first = login.clone();
    let job = tokio::spawn(async move { first.token().await });
    assert_exchange(&server.request().await, "job-proof");
    tokio::time::sleep(Duration::from_millis(250)).await;
    release.send(()).unwrap();
    assert!(job.await.unwrap().unwrap_err().retryable());
    assert_eq!(login.token().await.unwrap(), "fresh");
    assert_exchange(&server.request().await, "job-proof");
}

#[tokio::test]
async fn invalid_responses_and_refusals_are_redacted() {
    for body in [
        json!([]),
        json!({"access_token":""}),
        json!({"access_token":"  "}),
        json!({"access_token":"secret\nheader"}),
        json!({"access_token":true}),
        json!({"access_token":"secret","expires_in":null}),
        json!({"access_token":"secret","expires_in":true}),
        json!({"access_token":"secret","expires_in":"3600"}),
        json!({"access_token":"secret","expires_in":0}),
        json!({"access_token":"secret","expires_in":-1}),
        json!({"access_token":"secret","expires_in":1e100}),
    ] {
        let server = Server::new(vec![response(200, body, "")]);
        let error = login(&server).token().await.unwrap_err();
        assert!(!error.retryable());
        assert!(!format!("{error:?} {error}").contains("secret"));
    }
    for (status, retryable) in [
        (400, false),
        (401, false),
        (403, false),
        (429, true),
        (500, true),
        (503, true),
    ] {
        let server = Server::new(vec![response(
            status,
            json!({"error":"job-proof","error_description":"runner-secret"}),
            "",
        )]);
        let login = login(&server);
        let error = login.token().await.unwrap_err();
        assert_eq!(error.retryable(), retryable);
        let text = format!("{login:?} {error:?} {error}");
        for secret in ["job-proof", "runner-secret"] {
            assert!(!text.contains(secret));
        }
    }
}

#[tokio::test]
async fn default_expiry_and_malformed_json() {
    let server = Server::new(vec![response(200, json!({"access_token":"one"}), "")]);
    let login = login(&server);
    assert_eq!(login.token().await.unwrap(), "one");
    assert_eq!(login.token().await.unwrap(), "one");
    for body in ["secret not-json".into(), "s".repeat(64 * 1024 + 1)] {
        let server = Server::new(vec![response(200, body, "")]);
        let error = self::login(&server).token().await.unwrap_err();
        assert!(!error.retryable());
        assert!(!error.to_string().contains("secret"));
    }
}

#[tokio::test]
async fn redirects_never_forward_runner_or_workload_credentials() {
    let sink = Server::new(vec![]);
    for issuer in [false, true] {
        let redirect = Server::new(vec![response(
            307,
            "",
            &format!("Location: {}/stolen\r\n", sink.url),
        )]);
        let loom = Server::new(vec![]);
        let login = if issuer {
            MachineLogin::github_actions(
                &loom.url,
                "build-agent",
                &redirect.url,
                "runner-secret",
                "audience",
            )
            .unwrap()
        } else {
            login(&redirect)
        };
        assert!(!login.token().await.unwrap_err().retryable());
        redirect.request().await;
        assert!(sink.requests.lock().await.try_recv().is_err());
        assert!(loom.requests.lock().await.try_recv().is_err());
    }
}

#[tokio::test]
async fn timeout_and_waiting_have_one_budget() {
    let (server, release) = Server::with_response_gate(vec![tokens("one", 3600.0)], 0);
    let login = login(&server);
    let first = login.clone();
    let job = tokio::spawn(async move { first.token().await });
    server.request().await;
    let waiting = login.clone().timeout(Duration::from_millis(40)).unwrap();
    let result = tokio::time::timeout(Duration::from_millis(150), waiting.token())
        .await
        .unwrap();
    assert!(result.unwrap_err().retryable());
    release.send(()).unwrap();
    assert_eq!(job.await.unwrap().unwrap(), "one");
    assert_eq!(login.token().await.unwrap(), "one");
    let server = Server::new(vec!["hold".into()]);
    let login = self::login(&server)
        .timeout(Duration::from_millis(40))
        .unwrap();
    assert!(
        tokio::time::timeout(Duration::from_millis(150), login.token())
            .await
            .unwrap()
            .unwrap_err()
            .retryable()
    );
}

#[tokio::test]
async fn cancellation_does_not_discard_completed_acquisition() {
    let (server, release) = Server::with_response_gate(vec![tokens("one", 3600.0), ok()], 0);
    let login = login(&server);
    let caller = Client::builder("org", "ns", "bot")
        .credential_provider(login.clone())
        .build()
        .unwrap();
    let job = tokio::spawn(async move { caller.get("key").await });
    server.request().await;
    job.abort();
    release.send(()).unwrap();
    assert_eq!(login.token().await.unwrap(), "one");
    Client::builder("org", "ns", "bot")
        .credential_provider(login)
        .build()
        .unwrap()
        .get("key")
        .await
        .unwrap();
    assert!(server.request().await.line.contains("/v1/memory.get"));
}

#[tokio::test]
async fn github_malformed_proof_and_file_errors_do_not_exchange() {
    for body in [json!({}), json!({"value":true}), json!({"value":" "})] {
        let issuer = Server::new(vec![response(200, body, "")]);
        let loom = Server::new(vec![]);
        let login =
            MachineLogin::github_actions(&loom.url, "build-agent", &issuer.url, "runner", "aud")
                .unwrap();
        assert!(!login.token().await.unwrap_err().retryable());
        assert!(loom.requests.lock().await.try_recv().is_err());
    }
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("proof");
    let server = Server::new(vec![]);
    let login = MachineLogin::from_token_file(&server.url, "build-agent", &path).unwrap();
    assert!(login.token().await.unwrap_err().retryable());
    for data in [vec![], vec![0xff], vec![b'a'; 1024 * 1024 + 1]] {
        std::fs::write(&path, data).unwrap();
        assert!(!login.token().await.unwrap_err().retryable());
    }
    assert!(server.requests.lock().await.try_recv().is_err());
}

#[test]
fn binding_configuration_and_unwind_safety() {
    fn unwind<T: std::panic::UnwindSafe + std::panic::RefUnwindSafe>() {}
    unwind::<MachineLogin>();
    let login = MachineLogin::from_token("https://loom.example/prefix/", "bot", "proof").unwrap();
    assert_eq!(login.server(), Some("https://loom.example/prefix"));
    assert!(Client::builder("org", "ns", "bot")
        .base_url("https://other.example")
        .credential_provider(login.clone())
        .build()
        .is_err());
    assert!(Client::builder("org", "ns", "bot")
        .api_key("key")
        .credential_provider(login)
        .build()
        .is_err());
    for url in [
        "file:///tmp/token",
        "https://user:secret@loom.example",
        "https://loom.example/#secret",
        "https://loom.example/?secret",
    ] {
        assert!(MachineLogin::from_token(url, "bot", "proof").is_err());
    }
    assert!(MachineLogin::from_token("https://loom.example", "", "proof").is_err());
    assert!(MachineLogin::from_token("https://loom.example", "bot", " ").is_err());
    assert!(
        MachineLogin::from_token("https://loom.example", "bot", "proof")
            .unwrap()
            .timeout(Duration::ZERO)
            .is_err()
    );
}

#[tokio::test]
async fn file_upload_download_and_stream_establishment_replace_credentials() {
    use clickhouse_loom::AssistantEvent;
    let server = Server::new(vec![
        tokens("one", 3600.0),
        response(401, "{}", ""),
        tokens("two", 3600.0),
        response(
            201,
            json!({"upload_id":"up","namespace":"ns","sha256":"digest","size":3,"filename":"a.txt","format":"text","expires_at":""}),
            "",
        ),
        response(401, "{}", ""),
        tokens("three", 3600.0),
        response(200, "abc", ""),
        response(401, "{}", ""),
        tokens("four", 3600.0),
        response(200, stream_body(), "Content-Type: text/event-stream\r\n"),
    ]);
    let client = client(&server);
    assert_eq!(
        client
            .knowledge_upload(b"abc".to_vec(), "a.txt")
            .await
            .unwrap()
            .upload_id,
        "up"
    );
    assert_eq!(
        client.knowledge_download("repo://a.txt").await.unwrap(),
        b"abc"
    );
    let mut stream = client.assistant().stream("hello").await.unwrap();
    assert_eq!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Text("answer".into())
    );
    assert!(matches!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Answer(_)
    ));
    assert!(stream.next().await.is_none());
    let mut requests = Vec::new();
    for _ in 0..10 {
        requests.push(server.request().await);
    }
    for (first, second, token) in [(1, 3, "two"), (4, 6, "three"), (7, 9, "four")] {
        assert_eq!(requests[first].line, requests[second].line);
        assert_eq!(requests[first].raw, requests[second].raw);
        assert_eq!(
            requests[second].headers["authorization"],
            format!("Bearer {token}")
        );
    }
}

#[cfg(feature = "blocking")]
#[tokio::test]
async fn blocking_client_uses_same_provider_for_operations_routes_and_streams() {
    let server = Server::new(vec![
        tokens("one", 3600.0),
        response(401, "{}", ""),
        tokens("two", 3600.0),
        ok(),
        response(200, "abc", ""),
        response(200, stream_body(), "Content-Type: text/event-stream\r\n"),
    ]);
    let login = login(&server);
    std::thread::spawn(move || {
        use clickhouse_loom::AssistantEvent;
        let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
            .credential_provider(login)
            .build()
            .unwrap();
        assert!(!client.get("key").unwrap().found);
        assert_eq!(
            client.request(RouteRequest::get("/data")).unwrap().bytes,
            b"abc"
        );
        let mut stream = client.assistant().stream("hi").unwrap();
        assert_eq!(
            stream.next().unwrap().unwrap(),
            AssistantEvent::Text("answer".into())
        );
        assert!(matches!(
            stream.next().unwrap().unwrap(),
            AssistantEvent::Answer(_)
        ));
    })
    .join()
    .unwrap();
    for _ in 0..6 {
        server.request().await;
    }
}

fn stream_body() -> String {
    format!(
        "data: {}\n\ndata: [DONE]\n\n",
        json!({
            "object":"chat.completion.chunk",
            "id":"run-one",
            "choices":[{"delta":{"content":"answer"}}]
        })
    )
}

#[tokio::test]
async fn second_rejection_invalidates_cache_for_the_next_operation_or_route() {
    for route in [false, true] {
        let success = if route { response(200, "ok", "") } else { ok() };
        let server = Server::new(vec![
            tokens("one", 3600.0),
            response(401, "{}", ""),
            tokens("two", 3600.0),
            response(401, "{}", ""),
            tokens("three", 3600.0),
            success,
        ]);
        let client = client(&server);
        if route {
            assert!(client.request(RouteRequest::get("/data")).await.is_err());
        } else {
            assert!(client.get("key").await.is_err());
        }
        for _ in 0..4 {
            server.request().await;
        }
        assert!(server.requests.lock().await.try_recv().is_err());
        if route {
            client.request(RouteRequest::get("/data")).await.unwrap();
        } else {
            client.get("key").await.unwrap();
        }
        assert_exchange(&server.request().await, "job-proof");
        assert_eq!(
            server.request().await.headers["authorization"],
            "Bearer three"
        );
    }
}

#[tokio::test]
async fn repeated_exchange_response_does_not_resurrect_rejected_token() {
    let server = Server::new(vec![
        tokens("one", 3600.0),
        tokens("one", 3600.0),
        tokens("two", 3600.0),
    ]);
    let login = login(&server);
    assert_eq!(login.token().await.unwrap(), "one");
    assert!(login.refresh("one").await.is_err());
    assert_eq!(login.token().await.unwrap(), "two");
}

#[test]
fn blocking_pool_queue_is_inside_acquisition_timeout() {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .max_blocking_threads(1)
        .build()
        .unwrap();
    let login = MachineLogin::from_token("http://localhost:1", "bot", "proof")
        .unwrap()
        .timeout(Duration::from_millis(40))
        .unwrap();
    let result = runtime.block_on(async {
        let (started, entered) = std::sync::mpsc::channel();
        let (release, wait) = std::sync::mpsc::channel();
        let occupied = tokio::task::spawn_blocking(move || {
            started.send(()).unwrap();
            wait.recv_timeout(Duration::from_secs(2)).unwrap();
        });
        entered.recv_timeout(Duration::from_secs(2)).unwrap();
        let result = tokio::time::timeout(Duration::from_millis(150), login.token()).await;
        release.send(()).unwrap();
        occupied.await.unwrap();
        result
    });
    assert!(result
        .expect("provider must enforce its own queue deadline")
        .unwrap_err()
        .retryable());
}

#[tokio::test]
async fn rejection_during_proactive_renewal_survives_repeated_success_or_failure() {
    for response in [tokens("one", 3600.0), super::response(503, "{}", "")] {
        let (server, release) = Server::with_response_gate(
            vec![tokens("one", 0.4), response, tokens("two", 3600.0)],
            1,
        );
        let login = login(&server);
        assert_eq!(login.token().await.unwrap(), "one");
        server.request().await;
        tokio::time::sleep(Duration::from_millis(220)).await;
        let proactive = login.clone();
        let job = tokio::spawn(async move { proactive.token().await });
        server.request().await;
        login.invalidate("one");
        let concurrent = login.clone();
        let refresh = tokio::spawn(async move { concurrent.refresh("one").await });
        release.send(()).unwrap();
        assert!(
            job.await.unwrap().is_err(),
            "a recorded rejection must survive in-flight renewal"
        );
        assert_eq!(refresh.await.unwrap().unwrap(), "two");
        assert_eq!(login.token().await.unwrap(), "two");
        assert_exchange(&server.request().await, "job-proof");
    }
}

#[tokio::test]
async fn stream_failure_after_text_does_not_exchange_or_restart() {
    let body = format!(
        "data: {}\n\ndata: {}\n\n",
        json!({"object":"chat.completion.chunk","id":"run-one","choices":[{"delta":{"content":"partial"}}]}),
        json!({"error":{"status":401,"code":"AUTH_INVALID","message":"stream refused","retryable":false}})
    );
    let server = Server::new(vec![
        tokens("one", 3600.0),
        response(200, body, "Content-Type: text/event-stream\r\n"),
    ]);
    let client = client(&server);
    let mut stream = client.assistant().stream("hello").await.unwrap();
    assert!(matches!(
        stream.next().await.unwrap().unwrap(),
        clickhouse_loom::AssistantEvent::Text(_)
    ));
    assert!(stream.next().await.unwrap().is_err());
    assert!(stream.next().await.is_none());
    assert_exchange(&server.request().await, "job-proof");
    server.request().await;
    assert!(server.requests.lock().await.try_recv().is_err());
}
