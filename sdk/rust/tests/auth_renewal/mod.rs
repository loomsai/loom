use super::*;
use clickhouse_loom::StoredLogin;

fn credentials(server: &Server, expires: u64) -> (tempfile::TempDir, StoredLogin) {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("credentials");
    std::fs::write(&path, json!({
        "extra": "keep",
        "profiles": {
            "test": {"server": server.url, "access_token": "old", "refresh_token": "refresh-old",
                     "expires_at": expires, "session": "session", "marked": true, "custom": 7},
            "other": {"server": "https://other.example", "custom": 8}
        }
    }).to_string()).unwrap();
    (dir, StoredLogin::from_file(path, "test").unwrap())
}

fn discovery(url: &str) -> String {
    response(
        200,
        json!({
            "device_authorization_endpoint": format!("{url}/oauth/device"),
            "token_endpoint": format!("{url}/oauth/token")
        }),
        "",
    )
}

fn tokens() -> String {
    response(
        200,
        r#"{"access_token":"new","refresh_token":"refresh-new","expires_in":3600}"#,
        "Loom-Sessions: 1\r\n",
    )
}

fn ok() -> String {
    response(200, json!({"found":false, "version":VERSION}), "")
}

fn client(server: &Server, login: StoredLogin) -> Client {
    Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(login)
        .build()
        .unwrap()
}

fn expiring_soon() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs()
        + 30
}

/// The text of the credential error that advises `line`.
fn sign_in_text(line: &str) -> String {
    format!("credential error: login session is unavailable; run `{line}` again")
}

#[tokio::test]
async fn a_session_error_names_the_sign_in_of_its_profile_and_server() {
    let refused = |status: u16, body: &'static str| {
        Server::respond_with(move |url| {
            vec![
                discovery(url),
                response(status, body, "Loom-Sessions: 1\r\n"),
            ]
        })
    };
    let expected = |server: &Server| {
        sign_in_text(&format!(
            "loom login --server {} --profile test",
            server.url
        ))
    };

    // The server no longer knows the refresh token: the entry is dropped, so the text
    // alone says where the profile had signed in.
    let server = refused(400, r#"{"error":"invalid_grant"}"#);
    let (dir, login) = credentials(&server, 0);
    let error = client(&server, login).get("key").await.unwrap_err();
    assert_eq!(error.to_string(), expected(&server));
    assert!(saved(&dir)["profiles"].get("test").is_none());

    // A refusal that is no `invalid_grant` keeps the entry.
    let server = refused(401, "{}");
    let (dir, login) = credentials(&server, 0);
    let error = client(&server, login).get("key").await.unwrap_err();
    assert_eq!(error.to_string(), expected(&server));
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-old"
    );

    // No refresh token to renew with: nothing is sent, though the server would answer.
    let server = Server::respond_with(|url| vec![discovery(url), tokens()]);
    let (dir, login) = credentials(&server, 0);
    let mut data = saved(&dir);
    data["profiles"]["test"]["refresh_token"] = "".into();
    std::fs::write(dir.path().join("credentials"), data.to_string()).unwrap();
    let error = client(&server, login).get("key").await.unwrap_err();
    assert_eq!(error.to_string(), expected(&server));
    assert!(
        tokio::time::timeout(Duration::from_millis(100), server.request())
            .await
            .is_err(),
        "a session without a refresh token must send nothing"
    );

    // The entry is removed after the client is built.
    let server = Server::new(vec![]);
    let (dir, login) = credentials(&server, u64::MAX);
    let client = client(&server, login);
    let mut data = saved(&dir);
    data["profiles"].as_object_mut().unwrap().remove("test");
    std::fs::write(dir.path().join("credentials"), data.to_string()).unwrap();
    let error = client.get("key").await.unwrap_err();
    assert_eq!(error.to_string(), expected(&server));
}

#[tokio::test]
async fn a_login_that_cannot_be_built_names_the_sign_in_of_its_profile() {
    let server = Server::new(vec![]);
    let (dir, _login) = credentials(&server, u64::MAX);
    let path = dir.path().join("credentials");
    let text = |profile: &str| {
        StoredLogin::from_file(&path, profile)
            .unwrap_err()
            .to_string()
    };
    let absent = sign_in_text("loom login --profile absent");

    assert_eq!(text("absent"), absent);
    assert_eq!(
        text("it's mine"),
        sign_in_text(r#"loom login --profile 'it'"'"'s mine'"#)
    );

    let mut data = saved(&dir);
    data["profiles"]["absent"] = json!({"access_token": "old"});
    std::fs::write(&path, data.to_string()).unwrap();
    assert_eq!(text("absent"), absent);

    std::fs::write(&path, "{").unwrap();
    assert_eq!(text("absent"), absent);
}

#[tokio::test]
async fn blocked_publication_claim_does_not_spend_refresh_tokens() {
    blocked_publication_cases(false).await;
}

#[cfg(feature = "blocking")]
#[tokio::test]
async fn blocking_blocked_publication_claim_does_not_spend_refresh_tokens() {
    blocked_publication_cases(true).await;
}

async fn blocked_publication_cases(blocking: bool) {
    for expires in [0, expiring_soon()] {
        for marker in [None, Some("abandoned writer")] {
            let server = Server::respond_with(|url| vec![discovery(url), tokens(), ok(), ok()]);
            let (dir, login) = credentials(&server, expires);
            let before = std::fs::read(dir.path().join("credentials")).unwrap();
            let claim = dir.path().join(".credentials.lock.d.breaking");
            std::fs::create_dir(&claim).unwrap();
            if let Some(marker) = marker {
                std::fs::write(claim.join("owner"), marker).unwrap();
            }
            assert!(!dir.path().join(".credentials.lock.d").exists());
            #[cfg(feature = "blocking")]
            let error = if blocking {
                let login = login.clone();
                std::thread::spawn(move || {
                    clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
                        .credential_provider(login)
                        .build()
                        .unwrap()
                        .get("blocked")
                        .unwrap_err()
                })
                .join()
                .unwrap()
            } else {
                client(&server, login.clone())
                    .get("blocked")
                    .await
                    .unwrap_err()
            };
            #[cfg(not(feature = "blocking"))]
            let error = {
                assert!(!blocking);
                client(&server, login.clone())
                    .get("blocked")
                    .await
                    .unwrap_err()
            };
            assert!(matches!(error, Error::Configuration(_)));
            assert_eq!(
                std::fs::read(dir.path().join("credentials")).unwrap(),
                before
            );
            assert!(claim.exists());
            assert_eq!(
                std::fs::read_to_string(claim.join("owner")).ok().as_deref(),
                marker
            );
            assert!(
                tokio::time::timeout(Duration::from_millis(100), server.request())
                    .await
                    .is_err(),
                "blocked publication must prevent credential HTTP requests"
            );
            // The operator clears both directories after the failed holder stops.
            std::fs::remove_dir_all(&claim).unwrap();
            let lock = dir.path().join(".credentials.lock.d");
            if lock.exists() {
                std::fs::remove_dir_all(lock).unwrap();
            }
            client(&server, login).get("after-removal").await.unwrap();
            assert_eq!(
                saved(&dir)["profiles"]["test"]["refresh_token"],
                "refresh-new"
            );
            assert!(server.request().await.line.contains("/.well-known"));
            let exchange = server.request().await;
            assert!(exchange.line.contains("/oauth/token"));
            assert!(String::from_utf8(exchange.raw)
                .unwrap()
                .contains("refresh_token=refresh-old"));
            assert_eq!(
                server.request().await.headers["authorization"],
                "Bearer new"
            );
        }
    }
}

#[tokio::test]
async fn publication_claim_is_held_during_refresh_and_save() {
    let server = Server::respond_with(|url| vec![discovery(url), "pair".into(), tokens(), ok()]);
    let (dir, login) = credentials(&server, 0);
    let caller = client(&server, login);
    let job = tokio::spawn(async move { caller.get("key").await });
    server.request().await;
    assert!(server.request().await.line.contains("/oauth/token"));
    let claim = dir.path().join(".credentials.lock.d.breaking");
    assert!(
        claim.exists(),
        "publication must be reserved before the exchange"
    );
    let marker: Value =
        serde_json::from_slice(&std::fs::read(claim.join("owner")).unwrap()).unwrap();
    assert_eq!(marker["kind"], "write");
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-old"
    );
    let peer = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("peer")
        .build()
        .unwrap();
    peer.call::<Value>("ops.health", &json!({}), Default::default())
        .await
        .unwrap();
    job.await.unwrap().unwrap();
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-new"
    );
    assert!(!claim.exists());
    assert!(!dir.path().join(".credentials.lock.d").exists());
}

#[tokio::test]
async fn changed_lock_owner_during_refresh_cannot_publish_tokens() {
    let server = Server::respond_with(|url| vec![discovery(url), "pair".into(), tokens(), ok()]);
    let (dir, login) = credentials(&server, 0);
    let before = std::fs::read(dir.path().join("credentials")).unwrap();
    let caller = client(&server, login);
    let job = tokio::spawn(async move { caller.get("key").await });
    server.request().await;
    assert!(server.request().await.line.contains("/oauth/token"));
    let owner = dir.path().join(".credentials.lock.d/owner");
    std::fs::write(&owner, "successor").unwrap();
    let peer = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("peer")
        .build()
        .unwrap();
    peer.call::<Value>("ops.health", &json!({}), Default::default())
        .await
        .unwrap();
    let error = job.await.unwrap().unwrap_err();
    assert!(matches!(error, Error::Configuration(_)));
    assert_eq!(
        error.to_string(),
        format!(
            "invalid client configuration: credentials lock ownership was lost; \
             run `loom login --server {} --profile test` again",
            server.url
        )
    );
    assert_eq!(
        std::fs::read(dir.path().join("credentials")).unwrap(),
        before
    );
    assert_eq!(std::fs::read_to_string(owner).unwrap(), "successor");
}

#[tokio::test]
async fn unencodable_route_does_not_refresh_a_stored_profile() {
    let server = Server::respond_with(|url| vec![discovery(url), tokens(), ok(), ok()]);
    let (dir, login) = credentials(&server, 0);
    let before = std::fs::read(dir.path().join("credentials")).unwrap();
    let caller = client(&server, login);
    let unencodable = std::collections::HashMap::from([((1, 2), "value")]);
    let error = caller
        .request(clickhouse_loom::RouteRequest::post("/data").json(&unencodable))
        .await
        .unwrap_err();
    assert!(matches!(error, Error::Input(_)));
    assert_eq!(
        std::fs::read(dir.path().join("credentials")).unwrap(),
        before
    );
    assert!(
        tokio::time::timeout(Duration::from_millis(100), server.request())
            .await
            .is_err()
    );
    caller.get("valid").await.unwrap();
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-new"
    );
}

#[tokio::test]
async fn early_refresh_temporary_failure_uses_live_access_then_rotates() {
    for failure in [
        response(429, "{}", "Loom-Sessions: 1\r\n"),
        response(503, r#"{"error":"temporarily_unavailable"}"#, ""),
        response(400, r#"{"error":"invalid_grant"}"#, ""),
    ] {
        let server = Server::respond_with(|url| {
            vec![
                discovery(url),
                failure,
                ok(),
                discovery(url),
                tokens(),
                ok(),
            ]
        });
        let (dir, login) = credentials(&server, expiring_soon());
        let client = client(&server, login);
        client.get("first").await.unwrap();
        assert!(server.request().await.line.contains("/.well-known"));
        assert!(server.request().await.line.contains("/oauth/token"));
        assert_eq!(
            server.request().await.headers["authorization"],
            "Bearer old"
        );
        assert_eq!(saved(&dir)["profiles"]["test"]["access_token"], "old");
        assert_eq!(
            saved(&dir)["profiles"]["test"]["refresh_token"],
            "refresh-old"
        );
        client.get("second").await.unwrap();
        assert!(server.request().await.line.contains("/.well-known"));
        assert!(server.request().await.line.contains("/oauth/token"));
        assert_eq!(
            server.request().await.headers["authorization"],
            "Bearer new"
        );
        assert_eq!(
            saved(&dir)["profiles"]["test"]["refresh_token"],
            "refresh-new"
        );
    }
}

#[tokio::test]
async fn early_refresh_discovery_failure_uses_live_access() {
    for failure in ["close".into(), response(503, "{}", "")] {
        let server = Server::new(vec![failure, ok()]);
        let (dir, login) = credentials(&server, expiring_soon());
        client(&server, login).get("key").await.unwrap();
        assert!(server.request().await.line.contains("/.well-known"));
        assert_eq!(
            server.request().await.headers["authorization"],
            "Bearer old"
        );
        assert_eq!(
            saved(&dir)["profiles"]["test"]["refresh_token"],
            "refresh-old"
        );
    }
}

#[tokio::test]
async fn early_refresh_connect_failure_keeps_live_access() {
    use clickhouse_loom::CredentialProvider;
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let server = Server::new(vec![]);
    let (dir, _) = credentials(&server, expiring_soon());
    let mut data = saved(&dir);
    data["profiles"]["test"]["server"] = url.clone().into();
    std::fs::write(dir.path().join("credentials"), data.to_string()).unwrap();
    let worker = thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        read_request(&mut stream);
        // Close the listener before publishing discovery: the exchange cannot connect.
        drop(listener);
        stream.write_all(discovery(&url).as_bytes()).unwrap();
    });
    let login = StoredLogin::from_file(dir.path().join("credentials"), "test").unwrap();
    let result = login.token().await;
    worker.join().unwrap();
    assert_eq!(result.unwrap(), "old");
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-old"
    );
}

#[tokio::test]
async fn temporary_failure_after_business_401_never_reuses_rejected_access() {
    let server = Server::respond_with(|url| {
        vec![
            discovery(url),
            response(429, "{}", "Loom-Sessions: 1\r\n"),
            response(401, "{}", ""),
            discovery(url),
            response(503, r#"{"error":"temporarily_unavailable"}"#, ""),
            ok(),
        ]
    });
    let (dir, login) = credentials(&server, expiring_soon());
    assert!(matches!(
        client(&server, login).get("key").await,
        Err(Error::Credentials {
            retryable: true,
            ..
        })
    ));
    assert!(server.request().await.line.contains("/.well-known"));
    assert!(server.request().await.line.contains("/oauth/token"));
    assert_eq!(
        server.request().await.headers["authorization"],
        "Bearer old"
    );
    assert!(server.request().await.line.contains("/.well-known"));
    assert!(server.request().await.line.contains("/oauth/token"));
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-old"
    );
}

#[tokio::test]
async fn access_expiring_during_refresh_is_not_used_after_failure() {
    let server = Server::respond_with(|url| {
        vec![
            discovery(url),
            format!("delayed:{}", response(429, "{}", "Loom-Sessions: 1\r\n")),
            ok(),
        ]
    });
    let (dir, login) = credentials(&server, expiring_soon());
    let mut data = saved(&dir);
    let expires = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs_f64()
        + 0.1;
    data["profiles"]["test"]["expires_at"] = json!(expires);
    std::fs::write(dir.path().join("credentials"), data.to_string()).unwrap();
    assert!(client(&server, login).get("key").await.is_err());
    assert!(server.request().await.line.contains("/.well-known"));
    assert!(server.request().await.line.contains("/oauth/token"));
    assert_eq!(saved(&dir)["profiles"]["test"]["access_token"], "old");
}

#[tokio::test]
async fn valid_profile_sends_access_without_refresh() {
    let server = Server::new(vec![ok()]);
    let (_dir, login) = credentials(&server, u64::MAX);
    client(&server, login).get("key").await.unwrap();
    let request = server.request().await;
    assert!(request.line.contains("/v1/memory.get"));
    assert_eq!(request.headers["authorization"], "Bearer old");
}

#[tokio::test]
async fn expired_profile_rotates_before_business_and_preserves_metadata() {
    let server = Server::respond_with(|url| vec![discovery(url), tokens(), ok()]);
    let (dir, login) = credentials(&server, 0);
    client(&server, login).get("key").await.unwrap();
    assert!(server
        .request()
        .await
        .line
        .contains("/.well-known/oauth-authorization-server"));
    let exchange = server.request().await;
    assert!(exchange.line.contains("/oauth/token"));
    assert!(String::from_utf8(exchange.raw)
        .unwrap()
        .contains("refresh_token=refresh-old"));
    assert_eq!(
        server.request().await.headers["authorization"],
        "Bearer new"
    );
    let saved: Value =
        serde_json::from_slice(&std::fs::read(dir.path().join("credentials")).unwrap()).unwrap();
    assert_eq!(saved["profiles"]["test"]["refresh_token"], "refresh-new");
    assert_eq!(saved["profiles"]["test"]["custom"], 7);
    assert_eq!(saved["profiles"]["other"]["custom"], 8);
    assert_eq!(saved["extra"], "keep");
}

#[tokio::test]
async fn org_host_that_hands_sign_in_off_still_refreshes_there() {
    let handed =
        json!({"error": "sign_in_elsewhere", "authorization_server": "https://loom.example"});
    let server = Server::new(vec![response(404, handed, ""), tokens(), ok()]);
    let (dir, login) = credentials(&server, 0);
    client(&server, login).get("key").await.unwrap();
    assert!(server.request().await.line.contains("/.well-known"));
    let exchange = server.request().await;
    assert!(exchange.line.contains("POST /oauth/token"));
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-new"
    );
}

#[tokio::test]
async fn a_404_naming_no_sign_in_host_keeps_the_session_for_later() {
    let server = Server::new(vec![response(404, json!({"detail": "Not Found"}), "")]);
    let (dir, login) = credentials(&server, 0);
    assert!(client(&server, login).get("key").await.is_err());
    assert!(server.request().await.line.contains("/.well-known"));
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-old"
    );
}

#[tokio::test]
async fn provider_refreshes_401_once_with_stable_request_identity() {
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
    let server = Server::new(vec![response(401, "{}", ""), ok()]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(Provider)
        .build()
        .unwrap();
    client.set(SetRequest::new("key", "value")).await.unwrap();
    let first = server.request().await;
    let second = server.request().await;
    assert_eq!(first.headers["authorization"], "Bearer old");
    assert_eq!(second.headers["authorization"], "Bearer new");
    assert_eq!(
        first.headers["x-request-id"],
        second.headers["x-request-id"]
    );
    assert_eq!(
        first.headers["idempotency-key"],
        second.headers["idempotency-key"]
    );
    assert_eq!(second.headers["x-loom-retry-count"], "1");
}

#[tokio::test]
async fn stale_401_reads_authoritative_provider_instead_of_changed_cache() {
    use clickhouse_loom::{CredentialFuture, CredentialProvider};
    use std::sync::atomic::AtomicU8;
    struct Provider {
        phase: Arc<AtomicU8>,
        acquired: Arc<tokio::sync::Notify>,
    }
    impl CredentialProvider for Provider {
        fn token(&self) -> CredentialFuture<'_> {
            Box::pin(async move {
                let phase = self.phase.load(Ordering::SeqCst);
                if phase == 1 {
                    self.acquired.notify_one();
                }
                Ok(["A", "B", "C"][phase as usize].into())
            })
        }
    }
    let server = Server::new(vec![
        format!("delayed:{}", response(401, "{}", "")),
        ok(),
        ok(),
    ]);
    let phase = Arc::new(AtomicU8::new(0));
    let acquired = Arc::new(tokio::sync::Notify::new());
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(Provider {
            phase: phase.clone(),
            acquired: acquired.clone(),
        })
        .build()
        .unwrap();
    let first = client.clone();
    let first = tokio::spawn(async move { first.get("first").await });
    assert_eq!(server.request().await.headers["authorization"], "Bearer A");
    phase.store(1, Ordering::SeqCst);
    let second = client.clone();
    let second = tokio::spawn(async move { second.get("second").await });
    acquired.notified().await;
    phase.store(2, Ordering::SeqCst);
    first.await.unwrap().unwrap();
    second.await.unwrap().unwrap();
    let requests = [server.request().await, server.request().await];
    let replay = requests
        .iter()
        .find(|r| r.body["memory_key"] == "first")
        .unwrap();
    assert_eq!(replay.headers["authorization"], "Bearer C");
}

#[tokio::test]
async fn cancelling_dynamic_acquisition_does_not_drop_provider_result() {
    use base64::Engine;
    use clickhouse_loom::{CredentialFuture, CredentialProvider};
    struct Provider {
        started: Arc<tokio::sync::Notify>,
        release: Arc<tokio::sync::Notify>,
        finished: Arc<tokio::sync::Notify>,
    }
    impl CredentialProvider for Provider {
        fn token(&self) -> CredentialFuture<'_> {
            Box::pin(async move {
                self.started.notify_one();
                self.release.notified().await;
                let payload = base64::engine::general_purpose::URL_SAFE_NO_PAD
                    .encode(json!({"roles":["writer"]}).to_string());
                self.finished.notify_one();
                Ok(format!("h.{payload}.s"))
            })
        }
    }
    let started = Arc::new(tokio::sync::Notify::new());
    let release = Arc::new(tokio::sync::Notify::new());
    let finished = Arc::new(tokio::sync::Notify::new());
    let server = Server::new(vec![]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(Provider {
            started: started.clone(),
            release: release.clone(),
            finished: finished.clone(),
        })
        .build()
        .unwrap();
    let caller = client.clone();
    let job = tokio::spawn(async move { caller.get("cancelled").await });
    started.notified().await;
    job.abort();
    assert!(job.await.unwrap_err().is_cancelled());
    release.notify_one();
    tokio::time::timeout(Duration::from_secs(1), finished.notified())
        .await
        .unwrap();
    assert_eq!(client.token_claims().unwrap().roles, vec!["writer"]);
}

fn saved(dir: &tempfile::TempDir) -> Value {
    serde_json::from_slice(&std::fs::read(dir.path().join("credentials")).unwrap()).unwrap()
}

#[tokio::test]
async fn clones_and_independent_clients_share_one_refresh() {
    let server = Server::respond_with(|url| {
        let mut replies = vec![discovery(url), tokens()];
        replies.extend((0..8).map(|_| ok()));
        replies
    });
    let (_dir, login) = credentials(&server, 0);
    let first = client(&server, login.clone());
    let second = client(&server, login);
    let mut jobs = Vec::new();
    for i in 0..8 {
        let client = if i % 2 == 0 {
            first.clone()
        } else {
            second.clone()
        };
        jobs.push(tokio::spawn(async move { client.get("key").await }));
    }
    for job in jobs {
        job.await.unwrap().unwrap();
    }
    assert!(server.request().await.line.contains("/.well-known"));
    assert!(server.request().await.line.contains("/oauth/token"));
    for _ in 0..8 {
        assert_eq!(
            server.request().await.headers["authorization"],
            "Bearer new"
        );
    }
}

#[tokio::test]
async fn failed_refresh_keeps_old_pair_until_server_refuses_the_session() {
    for failure in [
        "close".to_owned(),
        response(200, "{", ""),
        response(200, "[]", ""),
        response(200, r#"{"access_token":"new"}"#, ""),
        response(500, "{}", "Loom-Sessions: 1\r\n"),
    ] {
        let server = Server::respond_with(|url| {
            vec![
                discovery(url),
                failure,
                discovery(url),
                response(400, r#"{"error":"invalid_grant"}"#, "Loom-Sessions: 1\r\n"),
            ]
        });
        let (dir, login) = credentials(&server, 0);
        let before = std::fs::read(dir.path().join("credentials")).unwrap();
        let client = client(&server, login);
        assert!(client.get("first").await.is_err());
        assert_eq!(
            std::fs::read(dir.path().join("credentials")).unwrap(),
            before
        );
        assert!(client.get("second").await.is_err());
        assert!(saved(&dir)["profiles"].get("test").is_none());
        assert_eq!(saved(&dir)["profiles"]["other"]["custom"], 8);
        for _ in 0..2 {
            assert!(server.request().await.line.contains("/.well-known"));
            let exchange = server.request().await;
            assert!(exchange.line.contains("/oauth/token"));
            assert!(String::from_utf8(exchange.raw)
                .unwrap()
                .contains("refresh_token=refresh-old"));
        }
    }
}

#[tokio::test]
async fn lost_response_with_live_access_falls_back_then_refreshes() {
    for failure in [
        "close".to_owned(),
        response(200, "{", ""),
        response(200, "[]", ""),
        response(500, "{}", ""),
    ] {
        let server = Server::respond_with(|url| {
            vec![
                discovery(url),
                failure,
                ok(),
                discovery(url),
                tokens(),
                ok(),
            ]
        });
        let (dir, login) = credentials(&server, expiring_soon());
        let before = std::fs::read(dir.path().join("credentials")).unwrap();
        let client = client(&server, login);
        client.get("first").await.unwrap();
        assert_eq!(
            std::fs::read(dir.path().join("credentials")).unwrap(),
            before
        );
        client.get("second").await.unwrap();
        assert_eq!(
            saved(&dir)["profiles"]["test"]["refresh_token"],
            "refresh-new"
        );
        for token in ["old", "new"] {
            assert!(server.request().await.line.contains("/.well-known"));
            assert!(server.request().await.line.contains("/oauth/token"));
            assert_eq!(
                server.request().await.headers["authorization"],
                format!("Bearer {token}")
            );
        }
    }
}

#[tokio::test]
async fn invalid_success_response_does_not_replace_old_pair() {
    for answer in [
        json!({"access_token":"new"}),
        json!({"access_token":"new", "refresh_token":"refresh-new", "expires_in":0}),
        json!({"access_token":"bad\nheader", "refresh_token":"refresh-new"}),
    ] {
        let server =
            Server::respond_with(|url| vec![discovery(url), response(200, &answer, ""), ok()]);
        let (dir, login) = credentials(&server, expiring_soon());
        let before = std::fs::read(dir.path().join("credentials")).unwrap();
        assert!(client(&server, login).get("key").await.is_err());
        assert_eq!(
            std::fs::read(dir.path().join("credentials")).unwrap(),
            before
        );
    }
}

#[tokio::test]
async fn temporary_failures_keep_token_and_allow_next_refresh() {
    for failure in [
        response(429, "{}", "Loom-Sessions: 1\r\n"),
        response(503, r#"{"error":"temporarily_unavailable"}"#, ""),
        response(400, r#"{"error":"invalid_grant"}"#, ""),
    ] {
        let server = Server::respond_with(|url| {
            vec![discovery(url), failure, discovery(url), tokens(), ok()]
        });
        let (dir, login) = credentials(&server, 0);
        let client = client(&server, login);
        assert!(client.get("key").await.is_err());
        assert_eq!(
            saved(&dir)["profiles"]["test"]["refresh_token"],
            "refresh-old"
        );
        client.get("key").await.unwrap();
        assert_eq!(
            saved(&dir)["profiles"]["test"]["refresh_token"],
            "refresh-new"
        );
    }
}

#[tokio::test]
async fn invalid_grant_drops_only_the_rejected_profile() {
    let server = Server::respond_with(|url| {
        vec![
            discovery(url),
            response(
                400,
                r#"{"error":"invalid_grant","error_description":"secret"}"#,
                "Loom-Sessions: 1\r\n",
            ),
            ok(),
        ]
    });
    let (dir, login) = credentials(&server, expiring_soon());
    let error = client(&server, login).get("key").await.unwrap_err();
    assert!(!format!("{error:?}").contains("secret"));
    assert!(saved(&dir)["profiles"].get("test").is_none());
    assert_eq!(saved(&dir)["profiles"]["other"]["custom"], 8);
}

#[tokio::test]
async fn suspended_org_refusal_says_why_and_keeps_the_profile() {
    let server = Server::respond_with(|url| {
        vec![
            discovery(url),
            response(
                403,
                r#"{"error":"access_denied","error_description":"org 'acme' is suspended"}"#,
                "Loom-Sessions: 1\r\n",
            ),
            ok(),
        ]
    });
    let (dir, login) = credentials(&server, expiring_soon());
    let error = format!("{:?}", client(&server, login).get("key").await.unwrap_err());
    assert!(error.contains("org 'acme' is suspended"));
    assert!(!error.contains("loom login"));
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-old"
    );
}

#[tokio::test]
async fn changed_profile_server_and_cross_origin_discovery_refuse_before_exchange() {
    let server = Server::new(vec![]);
    let (dir, login) = credentials(&server, expiring_soon());
    let client = client(&server, login);
    let mut data = saved(&dir);
    data["profiles"]["test"]["server"] = "https://other.example".into();
    std::fs::write(dir.path().join("credentials"), data.to_string()).unwrap();
    assert!(client.get("key").await.is_err());

    let server = Server::new(vec![response(
        200,
        json!({
            "device_authorization_endpoint": "https://other.example/oauth/device",
            "token_endpoint": "https://other.example/oauth/token"
        }),
        "",
    )]);
    let (dir, login) = credentials(&server, expiring_soon());
    assert!(self::client(&server, login).get("key").await.is_err());
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-old"
    );
}

#[tokio::test]
async fn rejected_profile_refreshes_once_and_routes_use_new_token() {
    let server = Server::respond_with(|url| {
        vec![
            response(401, "{}", ""),
            discovery(url),
            tokens(),
            response(401, "{}", ""),
        ]
    });
    let (_dir, login) = credentials(&server, u64::MAX);
    let client = client(&server, login);
    let error = client
        .request_with_options(
            clickhouse_loom::RouteRequest::post("/v1/example")
                .bytes("application/octet-stream", b"raw".to_vec()),
            Default::default(),
        )
        .await
        .unwrap_err();
    assert_eq!(error.metadata.unwrap().attempts, 2);
    let first = server.request().await;
    server.request().await;
    server.request().await;
    let last = server.request().await;
    assert_eq!(first.raw, last.raw);
    assert_eq!(first.headers["x-request-id"], last.headers["x-request-id"]);
    assert_eq!(last.headers["authorization"], "Bearer new");
}

#[tokio::test]
async fn server_binding_is_used_by_default_and_conflicts_are_rejected() {
    let server = Server::new(vec![ok()]);
    let (_dir, login) = credentials(&server, u64::MAX);
    assert!(Client::builder("org", "ns", "bot")
        .api_key("explicit")
        .credential_provider(login.clone())
        .build()
        .is_err());
    assert!(Client::builder("org", "ns", "bot")
        .base_url("https://other.example")
        .credential_provider(login.clone())
        .build()
        .is_err());
    assert!(Client::builder("org", "ns", "bot")
        .base_url(server.url.replacen("http:", "HTTP:", 1))
        .credential_provider(login.clone())
        .build()
        .is_ok());
    Client::builder("org", "ns", "bot")
        .api_key("")
        .credential_provider(login)
        .build()
        .unwrap()
        .get("key")
        .await
        .unwrap();
    assert_eq!(
        server.request().await.headers["authorization"],
        "Bearer old"
    );
}

#[tokio::test]
async fn independent_processes_share_the_rotated_profile() {
    let server = Server::respond_with(|url| vec![discovery(url), tokens(), ok(), ok()]);
    let (dir, _login) = credentials(&server, 0);
    let child = || {
        let mut command = Command::new(std::env::current_exe().unwrap());
        command
            .args(["--exact", "auth_renewal::process_child"])
            .env("LOOM_AUTH_CHILD_FILE", dir.path().join("credentials"));
        command
    };
    let (first, second) = tokio::join!(child().output(), child().output());
    for result in [first, second] {
        let result = result.unwrap();
        assert!(
            result.status.success(),
            "{}\n{}",
            String::from_utf8_lossy(&result.stdout),
            String::from_utf8_lossy(&result.stderr)
        );
    }
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-new"
    );
    server.request().await;
    server.request().await;
    for _ in 0..2 {
        assert_eq!(
            server.request().await.headers["authorization"],
            "Bearer new"
        );
    }
}

#[tokio::test]
async fn process_child() {
    let Some(path) = std::env::var_os("LOOM_AUTH_CHILD_FILE") else {
        return;
    };
    let login = StoredLogin::from_file(path, "test").unwrap();
    Client::builder("org", "ns", "bot")
        .credential_provider(login)
        .build()
        .unwrap()
        .get("key")
        .await
        .unwrap();
}

#[tokio::test]
async fn killed_refresh_process_keeps_pair_and_blocks_another_exchange() {
    let server = Server::respond_with(|url| {
        vec![
            discovery(url),
            "hold".into(),
            discovery(url),
            response(400, r#"{"error":"invalid_grant"}"#, "Loom-Sessions: 1\r\n"),
        ]
    });
    let (dir, _login) = credentials(&server, 0);
    let mut child = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "auth_renewal::process_child"])
        .env("LOOM_AUTH_CHILD_FILE", dir.path().join("credentials"))
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .unwrap();
    server.request().await;
    assert!(server.request().await.line.contains("/oauth/token"));
    child.kill().await.unwrap();
    child.wait().await.unwrap();
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-old"
    );
    assert_eq!(saved(&dir)["profiles"]["test"]["access_token"], "old");
    let claim = dir.path().join(".credentials.lock.d.breaking");
    assert!(
        claim.exists(),
        "a killed refresh leaves its publication reservation"
    );
    let before = std::fs::read(dir.path().join("credentials")).unwrap();
    // Simulate removal of the dead process's main lock, leaving its claim.
    std::fs::remove_dir_all(dir.path().join(".credentials.lock.d")).unwrap();
    let login = StoredLogin::from_file(dir.path().join("credentials"), "test").unwrap();
    let error = client(&server, login).get("next").await.unwrap_err();
    assert!(matches!(error, Error::Configuration(_)));
    assert_eq!(
        std::fs::read(dir.path().join("credentials")).unwrap(),
        before
    );
    assert!(claim.exists());
    assert!(
        tokio::time::timeout(Duration::from_millis(100), server.request())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn local_discovery_and_explicit_priority_use_private_home() {
    for (case, expected) in [
        ("profile", Some("old")),
        ("default", Some("old")),
        ("environment", Some("environment")),
        ("empty", Some("old")),
        ("fallback", Some("fallback")),
        ("cross_server", Some("fallback")),
        ("equivalent", Some("old")),
    ] {
        discovery_case(case, expected, false).await;
    }
}

#[tokio::test]
async fn empty_api_key_uses_environment_credentials() {
    discovery_case("empty_environment", Some("environment"), false).await;
}

#[tokio::test]
async fn damaged_discovery_uses_legacy_first_line() {
    discovery_regressions(false).await;
}

#[cfg(feature = "blocking")]
#[tokio::test]
async fn blocking_damaged_discovery_uses_legacy_first_line() {
    discovery_regressions(true).await;
}

#[tokio::test]
async fn legacy_token_uses_first_line() {
    discovery_case("legacy_multiline", Some("fallback"), false).await;
}

#[cfg(feature = "blocking")]
#[tokio::test]
async fn blocking_legacy_token_uses_first_line() {
    discovery_case("legacy_crlf", Some("fallback"), true).await;
}

async fn discovery_regressions(blocking: bool) {
    for (case, expected) in [
        ("corrupt", Some("fallback")),
        ("missing_profiles", Some("fallback")),
        ("invalid_profiles", Some("fallback")),
        ("unreadable", Some("fallback")),
        ("legacy_multiline", Some("fallback")),
        ("legacy_crlf", Some("fallback")),
        ("legacy_leading_blank", Some("fallback")),
        ("legacy_blank", None),
        ("explicit_corrupt", None),
        ("explicit_corrupt_at_server", None),
    ] {
        discovery_case(case, expected, blocking).await;
    }
}

#[tokio::test]
async fn empty_api_key_uses_profile_or_legacy_credentials() {
    for (case, expected) in [
        ("empty", Some("old")),
        ("empty_profile", Some("old")),
        ("empty_fallback", Some("fallback")),
        ("empty_no_credentials", None),
        ("explicit_environment", Some("explicit")),
    ] {
        discovery_case(case, expected, false).await;
    }
}

#[cfg(feature = "blocking")]
#[tokio::test]
async fn blocking_empty_api_key_follows_credential_discovery() {
    for (case, expected) in [
        ("empty_environment", Some("environment")),
        ("empty", Some("old")),
        ("empty_profile", Some("old")),
        ("empty_fallback", Some("fallback")),
        ("empty_no_credentials", None),
        ("explicit_environment", Some("explicit")),
    ] {
        discovery_case(case, expected, true).await;
    }
}

async fn discovery_case(case: &str, expected: Option<&str>, blocking: bool) {
    let server = Server::new(vec![ok()]);
    let (dir, _login) = credentials(&server, u64::MAX);
    std::fs::create_dir(dir.path().join(".loom")).unwrap();
    let mut data = saved(&dir);
    if case == "cross_server" {
        data["profiles"]["test"]["server"] = "https://other.example".into();
    }
    if case == "equivalent" {
        data["profiles"]["test"]["server"] = server.url.replacen("http:", "HTTP:", 1).into();
    }
    std::fs::write(dir.path().join(".loom/credentials"), data.to_string()).unwrap();
    std::fs::write(dir.path().join(".loom/token"), "fallback\n").unwrap();
    let path = dir.path().join(".loom/credentials");
    match case {
        "corrupt" | "explicit_corrupt" | "explicit_corrupt_at_server" => {
            std::fs::write(&path, "{").unwrap()
        }
        "missing_profiles" => std::fs::write(&path, "{}").unwrap(),
        "invalid_profiles" => std::fs::write(&path, r#"{"profiles":[]}"#).unwrap(),
        "unreadable" => {
            std::fs::remove_file(&path).unwrap();
            std::fs::create_dir(&path).unwrap();
        }
        case if case.starts_with("legacy_") => {
            std::fs::remove_file(&path).unwrap();
            let token = match case {
                "legacy_multiline" => "fallback\nignored\n",
                "legacy_crlf" => "fallback\r\nignored\r\n",
                "legacy_leading_blank" => "\n \nfallback\nignored\n",
                _ => " \r\n \n",
            };
            std::fs::write(path.with_file_name("token"), token).unwrap();
        }
        _ => {}
    }
    if case == "empty_no_credentials" {
        std::fs::remove_file(dir.path().join(".loom/credentials")).unwrap();
        std::fs::remove_file(dir.path().join(".loom/token")).unwrap();
    }
    let result = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "auth_renewal::discovery_child"])
        .env("HOME", dir.path())
        .env("USERPROFILE", dir.path())
        .env("LOOM_BASE_URL", &server.url)
        .env(
            "LOOM_PROFILE",
            if matches!(case, "fallback" | "empty_fallback") {
                "missing"
            } else {
                "test"
            },
        )
        .env_remove("LOOM_API_KEY")
        .env("LOOM_AUTH_DISCOVERY_CASE", case)
        .env("LOOM_AUTH_TEST_URL", &server.url)
        .env("LOOM_AUTH_DISCOVERY_BLOCKING", blocking.to_string())
        .output()
        .await
        .unwrap();
    assert!(
        result.status.success(),
        "{case}: {}\n{}",
        String::from_utf8_lossy(&result.stdout),
        String::from_utf8_lossy(&result.stderr)
    );
    if case.starts_with("explicit_corrupt") {
        return;
    }
    let request = server.request().await;
    assert_eq!(
        request.headers.get("authorization").cloned(),
        expected.map(|s| format!("Bearer {s}")),
        "{case}"
    );
}

/// What `build()` answers for a profile whose file cannot be read: the sign-in of the
/// profile, at the address given to `.base_url(...)` when one was given. The child's
/// `LOOM_BASE_URL` is set and is not named.
fn corrupt_profile_text(case: &str, url: &str) -> String {
    sign_in_text(&if case == "explicit_corrupt_at_server" {
        format!("loom login --server {url} --profile test")
    } else {
        "loom login --profile test".to_owned()
    })
}

#[tokio::test]
async fn discovery_child() {
    let Ok(case) = std::env::var("LOOM_AUTH_DISCOVERY_CASE") else {
        return;
    };
    let url = std::env::var("LOOM_AUTH_TEST_URL").unwrap();
    if matches!(
        case.as_str(),
        "environment" | "empty_environment" | "explicit_environment"
    ) {
        std::env::set_var("LOOM_API_KEY", "environment");
    }
    #[cfg(feature = "blocking")]
    if std::env::var("LOOM_AUTH_DISCOVERY_BLOCKING").as_deref() == Ok("true") {
        std::thread::spawn(move || {
            let builder = clickhouse_loom::blocking::Client::builder("org", "ns", "bot");
            let builder = if case == "explicit_environment" {
                builder.api_key("explicit")
            } else if case == "explicit_corrupt" {
                builder.profile("test")
            } else if case == "explicit_corrupt_at_server" {
                builder.base_url(&url).profile("test")
            } else if case == "empty_profile" {
                builder.api_key("").profile("test")
            } else {
                builder.api_key("")
            };
            if case.starts_with("explicit_corrupt") {
                assert_eq!(
                    builder.build().unwrap_err().to_string(),
                    corrupt_profile_text(&case, &url)
                );
            } else {
                builder.build().unwrap().get("key").unwrap();
            }
        })
        .join()
        .unwrap();
        return;
    }
    let builder = Client::builder("org", "ns", "bot");
    let builder = match case.as_str() {
        "profile" => builder.profile("test"),
        "explicit_corrupt" => builder.profile("test"),
        "explicit_corrupt_at_server" => builder.base_url(&url).profile("test"),
        "empty_profile" => builder.api_key("").profile("test"),
        "explicit_environment" => builder.api_key("explicit"),
        case if case.starts_with("empty") => builder.api_key(""),
        _ => builder,
    };
    if case.starts_with("explicit_corrupt") {
        assert_eq!(
            builder.build().unwrap_err().to_string(),
            corrupt_profile_text(&case, &url)
        );
    } else {
        builder.build().unwrap().get("key").await.unwrap();
    }
}

#[tokio::test]
async fn cancelling_the_waiter_still_saves_the_rotated_pair() {
    let server =
        Server::respond_with(|url| vec![discovery(url), format!("delayed:{}", tokens()), ok()]);
    let (dir, login) = credentials(&server, 0);
    let client = client(&server, login);
    let caller = client.clone();
    let job = tokio::spawn(async move { caller.get("cancelled").await });
    server.request().await;
    assert!(server.request().await.line.contains("/oauth/token"));
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-old"
    );
    job.abort();
    assert!(job.await.unwrap_err().is_cancelled());
    // This call waits for the detached refresh, then reads its persisted pair.
    client.get("next").await.unwrap();
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-new"
    );
    let business = server.request().await;
    assert_eq!(business.body["memory_key"], "next");
    assert_eq!(business.headers["authorization"], "Bearer new");
}

#[tokio::test]
async fn failed_save_does_not_report_refresh_success() {
    let server = Server::respond_with(|url| vec![discovery(url), format!("delayed:{}", tokens())]);
    let (dir, login) = credentials(&server, 0);
    let client = client(&server, login);
    let job = tokio::spawn(async move { client.get("key").await });
    server.request().await;
    server.request().await;
    assert_eq!(
        saved(&dir)["profiles"]["test"]["refresh_token"],
        "refresh-old"
    );
    let path = dir.path().join("credentials");
    std::fs::remove_file(&path).unwrap();
    std::fs::create_dir(&path).unwrap();
    let error = job.await.unwrap().unwrap_err();
    assert_eq!(
        error.to_string(),
        format!(
            "invalid client configuration: cannot save login credentials; \
             run `loom login --server {} --profile test` again",
            server.url
        )
    );
}

#[tokio::test]
async fn permission_cache_and_claims_follow_changed_credentials() {
    use base64::Engine;
    use clickhouse_loom::{CredentialFuture, CredentialProvider};
    struct Provider(Arc<AtomicBool>);
    impl CredentialProvider for Provider {
        fn token(&self) -> CredentialFuture<'_> {
            let role = if self.0.load(Ordering::SeqCst) {
                "writer"
            } else {
                "viewer"
            };
            let payload = base64::engine::general_purpose::URL_SAFE_NO_PAD
                .encode(json!({"org":"org", "namespaces":["ns"], "roles":[role]}).to_string());
            Box::pin(async move { Ok(format!("h.{payload}.s")) })
        }
    }
    let caps = json!({"build_commit":"build", "schema_version":"schema", "ops":[
        {"name":"memory.set", "path":"/v1/memory.set", "mcp_tool":"loom_memory_set",
         "mcp_tier":"core", "required_role":"writer", "budget_p99_ms":1000,
         "idempotent":true, "audit":true, "request_fields":[]}
    ]});
    let server = Server::new(vec![response(200, &caps, ""), response(200, &caps, "")]);
    let role = Arc::new(AtomicBool::new(false));
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(Provider(role.clone()))
        .build()
        .unwrap();
    assert_eq!(client.can_call("memory.set").await.unwrap(), Some(false));
    let first = server.request().await;
    role.store(true, Ordering::SeqCst);
    assert_eq!(client.can_call("memory.set").await.unwrap(), Some(true));
    let second = server.request().await;
    assert_ne!(
        first.headers["authorization"],
        second.headers["authorization"]
    );
    assert_eq!(client.token_claims().unwrap().roles, vec!["writer"]);
}

fn permission_token(role: &str, serial: usize) -> String {
    use base64::Engine;
    let payload = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(
        json!({"org":"org", "namespaces":["ns"], "roles":[role], "sub":serial.to_string()})
            .to_string(),
    );
    format!("h.{payload}.s")
}

fn permission_response() -> String {
    let ops: Vec<_> = [("memory.set", "writer"), ("memory.get", "viewer")]
        .into_iter()
        .map(|(name, role)| {
            json!({
                "name":name, "path":format!("/v1/{name}"), "mcp_tool":name,
                "mcp_tier":"core", "required_role":role, "budget_p99_ms":1000,
                "idempotent":true, "audit":true, "request_fields":[]
            })
        })
        .collect();
    response(
        200,
        json!({"build_commit":"build", "schema_version":"schema", "ops":ops}),
        "",
    )
}

struct PermissionProvider {
    calls: Arc<std::sync::atomic::AtomicUsize>,
    rotate: bool,
    refreshed: AtomicBool,
}

impl clickhouse_loom::CredentialProvider for PermissionProvider {
    fn token(&self) -> clickhouse_loom::CredentialFuture<'_> {
        let serial = self.calls.fetch_add(1, Ordering::SeqCst);
        let token = if self.refreshed.load(Ordering::SeqCst) {
            permission_token("writer", 100)
        } else {
            permission_token("viewer", if self.rotate { serial } else { 0 })
        };
        Box::pin(async move { Ok(token) })
    }

    fn refresh<'a>(&'a self, _rejected: &'a str) -> clickhouse_loom::CredentialFuture<'a> {
        Box::pin(async {
            self.refreshed.store(true, Ordering::SeqCst);
            Ok(permission_token("writer", 100))
        })
    }
}

fn permission_client(
    server: &Server,
    rotate: bool,
) -> (Client, Arc<std::sync::atomic::AtomicUsize>) {
    let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(PermissionProvider {
            calls: calls.clone(),
            rotate,
            refreshed: AtomicBool::new(false),
        })
        .build()
        .unwrap();
    (client, calls)
}

#[tokio::test]
async fn permissions_acquire_once_and_keep_the_request_claims() {
    let server = Server::new(vec![permission_response(), permission_response()]);
    let (client, calls) = permission_client(&server, true);
    let caps = client.permissions(Duration::ZERO).await.unwrap();
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    assert_eq!(caps.role(Some("ns")), Some("viewer"));
    assert_eq!(
        server.request().await.headers["authorization"],
        format!("Bearer {}", permission_token("viewer", 0))
    );
    assert_eq!(client.can_call("memory.set").await.unwrap(), Some(false));
    assert_eq!(calls.load(Ordering::SeqCst), 2);
    assert_eq!(
        server.request().await.headers["authorization"],
        format!("Bearer {}", permission_token("viewer", 1))
    );
}

#[tokio::test]
async fn permissions_reuse_cache_for_an_unchanged_provider_token() {
    let server = Server::new(vec![permission_response(), permission_response()]);
    let (client, calls) = permission_client(&server, false);
    assert_eq!(client.can_call("memory.set").await.unwrap(), Some(false));
    assert_eq!(client.can_call("memory.get").await.unwrap(), Some(true));
    assert_eq!(calls.load(Ordering::SeqCst), 2);
    server.request().await;
    assert!(
        tokio::time::timeout(Duration::from_millis(100), server.request())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn permissions_use_the_token_that_succeeded_after_401() {
    let server = Server::new(vec![
        response(401, "{}", ""),
        permission_response(),
        permission_response(),
    ]);
    let (client, calls) = permission_client(&server, false);
    let caps = client.permissions(Duration::ZERO).await.unwrap();
    assert_eq!(caps.role(Some("ns")), Some("writer"));
    assert_eq!(caps.can_call("memory.set", Some("ns")), Some(true));
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    assert_eq!(
        server.request().await.headers["authorization"],
        format!("Bearer {}", permission_token("viewer", 0))
    );
    assert_eq!(
        server.request().await.headers["authorization"],
        format!("Bearer {}", permission_token("writer", 100))
    );
    assert_eq!(client.can_call("memory.set").await.unwrap(), Some(true));
    assert_eq!(calls.load(Ordering::SeqCst), 2);
    assert!(
        tokio::time::timeout(Duration::from_millis(100), server.request())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn concurrent_token_change_keeps_claims_without_caching_an_old_response() {
    struct Provider(Arc<std::sync::RwLock<String>>);
    impl clickhouse_loom::CredentialProvider for Provider {
        fn token(&self) -> clickhouse_loom::CredentialFuture<'_> {
            let token = self.0.read().unwrap().clone();
            Box::pin(async move { Ok(token) })
        }
    }
    let server = Server::new(vec![
        "pair".into(),
        permission_response(),
        permission_response(),
        permission_response(),
    ]);
    let old = permission_token("viewer", 0);
    let new = permission_token("writer", 1);
    let token = Arc::new(std::sync::RwLock::new(old.clone()));
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(Provider(token.clone()))
        .build()
        .unwrap();
    let first = client.clone();
    let first = tokio::spawn(async move { first.permissions(Duration::from_secs(60)).await });
    let sent = server.request().await;
    *token.write().unwrap() = new.clone();
    client
        .call::<Value>("ops.health", &json!({}), Default::default())
        .await
        .unwrap();
    assert_eq!(
        server.request().await.headers["authorization"],
        format!("Bearer {new}")
    );
    let caps = first.await.unwrap().unwrap();
    assert_eq!(caps.role(Some("ns")), Some("viewer"));
    assert_eq!(sent.headers["authorization"], format!("Bearer {old}"));
    assert_eq!(caps.can_call("memory.set", Some("ns")), Some(false));
    assert_eq!(client.token_claims().unwrap().roles, ["writer"]);
    assert_eq!(
        client
            .permissions(Duration::from_secs(60))
            .await
            .unwrap()
            .role(Some("ns")),
        Some("writer")
    );
    assert_eq!(
        server.request().await.headers["authorization"],
        format!("Bearer {new}")
    );
    assert_eq!(client.can_call("memory.set").await.unwrap(), Some(true));
    assert!(
        tokio::time::timeout(Duration::from_millis(100), server.request())
            .await
            .is_err()
    );
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_permissions_bind_refresh_claims_and_reuse_cache() {
    let server = Server::new(vec![
        response(401, "{}", ""),
        permission_response(),
        permission_response(),
    ]);
    let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(PermissionProvider {
            calls: calls.clone(),
            rotate: false,
            refreshed: AtomicBool::new(false),
        })
        .build()
        .unwrap();
    assert_eq!(client.can_call("memory.set").unwrap(), Some(true));
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    assert_eq!(
        client
            .permissions(Duration::from_secs(60))
            .unwrap()
            .role(Some("ns")),
        Some("writer")
    );
    assert_eq!(calls.load(Ordering::SeqCst), 2);
    tokio::runtime::Runtime::new().unwrap().block_on(async {
        assert_eq!(
            server.request().await.headers["authorization"],
            format!("Bearer {}", permission_token("viewer", 0))
        );
        assert_eq!(
            server.request().await.headers["authorization"],
            format!("Bearer {}", permission_token("writer", 100))
        );
        assert!(
            tokio::time::timeout(Duration::from_millis(100), server.request())
                .await
                .is_err()
        );
    });
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_early_refresh_temporary_failure_uses_live_access_then_rotates() {
    let server = Server::respond_with(|url| {
        vec![
            discovery(url),
            response(429, "{}", "Loom-Sessions: 1\r\n"),
            ok(),
            discovery(url),
            tokens(),
            ok(),
        ]
    });
    let (dir, login) = credentials(&server, expiring_soon());
    let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .credential_provider(login)
        .build()
        .unwrap();
    client.get("first").unwrap();
    assert_eq!(saved(&dir)["profiles"]["test"]["access_token"], "old");
    client.get("second").unwrap();
    assert_eq!(saved(&dir)["profiles"]["test"]["access_token"], "new");
    let runtime = tokio::runtime::Runtime::new().unwrap();
    runtime.block_on(async {
        assert!(server.request().await.line.contains("/.well-known"));
        assert!(server.request().await.line.contains("/oauth/token"));
        assert_eq!(
            server.request().await.headers["authorization"],
            "Bearer old"
        );
        assert!(server.request().await.line.contains("/.well-known"));
        assert!(server.request().await.line.contains("/oauth/token"));
        assert_eq!(
            server.request().await.headers["authorization"],
            "Bearer new"
        );
    });
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_client_uses_and_saves_renewed_credentials() {
    let server = Server::respond_with(|url| vec![discovery(url), tokens(), ok()]);
    let (dir, login) = credentials(&server, 0);
    clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .credential_provider(login)
        .build()
        .unwrap()
        .get("key")
        .unwrap();
    assert_eq!(saved(&dir)["profiles"]["test"]["access_token"], "new");
}
