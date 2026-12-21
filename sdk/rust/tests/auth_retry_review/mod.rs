use super::*;
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use clickhouse_loom::{CallOptions, CredentialFuture, CredentialProvider, RouteRequest};
use std::sync::atomic::AtomicUsize;

struct Switching {
    calls: Arc<AtomicUsize>,
    first: String,
    second: String,
    refreshed: String,
}
impl CredentialProvider for Switching {
    fn token(&self) -> CredentialFuture<'_> {
        Box::pin(async move {
            if self.calls.fetch_add(1, Ordering::SeqCst) == 0 {
                Ok(self.first.clone())
            } else {
                Ok(self.second.clone())
            }
        })
    }
    fn refresh<'a>(&'a self, _: &'a str) -> CredentialFuture<'a> {
        Box::pin(async { Ok(self.refreshed.clone()) })
    }
}

fn token(subject: &str, version: u8) -> String {
    format!(
        "h.{}.s",
        URL_SAFE_NO_PAD.encode(json!({"org":"org", "sub":subject, "v":version}).to_string())
    )
}

fn make_client(server: &Server, refreshed: String) -> (Client, Arc<AtomicUsize>) {
    let calls = Arc::new(AtomicUsize::new(0));
    let mut retry = RetryPolicy::default();
    retry.backoff = Duration::ZERO;
    retry.backoff_jitter = 0.0;
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(Switching {
            calls: calls.clone(),
            first: token("alice", 1),
            second: token("bob", 1),
            refreshed,
        })
        .retry(retry)
        .build()
        .unwrap();
    (client, calls)
}

fn success() -> String {
    response(200, json!({"found":false, "version":VERSION}), "")
}

#[tokio::test]
async fn ambiguous_write_keeps_token_and_server_replay_scope() {
    let server = Server::new(vec!["hold-body".into(), success()]);
    let (client, calls) = make_client(&server, token("bob", 2));
    let answer = client
        .call::<Value>(
            "memory.set",
            &SetRequest::new("key", "value"),
            CallOptions::default().timeout(Duration::from_millis(40)),
        )
        .await
        .unwrap();
    let first = server.request().await;
    let second = server.request().await;
    assert_eq!(answer.metadata.attempts, 2);
    assert_eq!(
        first.headers["authorization"],
        second.headers["authorization"]
    );
    assert_eq!(
        first.headers["idempotency-key"],
        second.headers["idempotency-key"]
    );
    assert_eq!(first.body, second.body);
    assert_eq!(calls.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn ambiguous_write_refuses_changed_or_unknown_principal_after_401() {
    for replacement in [token("bob", 2), "opaque-replacement".into()] {
        let server = Server::new(vec![
            "hold-body".into(),
            response(401, "{}", "X-Request-Id: rejected-attempt\r\n"),
            success(),
        ]);
        let (client, _) = make_client(&server, replacement);
        let failure = client
            .call::<Value>(
                "memory.set",
                &SetRequest::new("key", "value"),
                CallOptions::default().timeout(Duration::from_millis(40)),
            )
            .await
            .unwrap_err();
        assert!(matches!(failure.error, Error::Transport(_)));
        let metadata = failure.metadata.unwrap();
        assert_eq!(metadata.attempts, 2);
        assert_eq!(metadata.request_id, "rejected-attempt");
        let first = server.request().await;
        let second = server.request().await;
        assert_eq!(
            first.headers["authorization"],
            second.headers["authorization"]
        );
        assert!(server.requests.lock().await.try_recv().is_err());
    }
}

#[tokio::test]
async fn ambiguous_write_can_renew_same_principal() {
    let server = Server::new(vec!["hold-body".into(), response(401, "{}", ""), success()]);
    let renewed = token("alice", 2);
    let (client, _) = make_client(&server, renewed.clone());
    let result = client
        .call::<Value>(
            "memory.set",
            &SetRequest::new("key", "value"),
            CallOptions::default().timeout(Duration::from_millis(40)),
        )
        .await
        .unwrap();
    assert_eq!(result.metadata.attempts, 3);
    let first = server.request().await;
    let retry = server.request().await;
    let refreshed = server.request().await;
    assert_eq!(
        first.headers["authorization"],
        retry.headers["authorization"]
    );
    assert_eq!(
        refreshed.headers["authorization"],
        format!("Bearer {renewed}")
    );
    assert_eq!(
        first.headers["idempotency-key"],
        refreshed.headers["idempotency-key"]
    );
}

#[tokio::test]
async fn ambiguous_no_replay_call_resends_under_changed_principal() {
    // The server keeps no replay of this op, so the changed principal loses nothing.
    let server = Server::new(vec!["hold-body".into(), response(401, "{}", ""), success()]);
    let replacement = token("bob", 2);
    let (client, _) = make_client(&server, replacement.clone());
    let result = client
        .call::<Value>(
            "knowledge.source.push_status",
            &json!({"name": "source"}),
            CallOptions::default().timeout(Duration::from_millis(40)),
        )
        .await
        .unwrap();
    assert_eq!(result.metadata.attempts, 3);
    let first = server.request().await;
    let retry = server.request().await;
    let refreshed = server.request().await;
    assert_eq!(
        first.headers["authorization"],
        retry.headers["authorization"]
    );
    assert_eq!(
        refreshed.headers["authorization"],
        format!("Bearer {replacement}")
    );
}

struct FailingAfterFirst(AtomicUsize);
impl CredentialProvider for FailingAfterFirst {
    fn token(&self) -> CredentialFuture<'_> {
        Box::pin(async {
            if self.0.fetch_add(1, Ordering::SeqCst) == 0 {
                Ok("live".into())
            } else {
                Err(Error::Configuration("provider unavailable".into()))
            }
        })
    }
}

#[tokio::test]
async fn paced_route_credential_failure_keeps_last_dispatch_metadata() {
    let server = Server::new(vec![response(
        429,
        "{}",
        "Retry-After: 0.001\r\nX-Request-Id: paced-attempt\r\n",
    )]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(FailingAfterFirst(AtomicUsize::new(0)))
        .build()
        .unwrap();
    let failure = client
        .request_with_options(RouteRequest::get("/data"), CallOptions::default())
        .await
        .unwrap_err();
    assert!(matches!(failure.error, Error::Configuration(_)));
    let metadata = failure.metadata.expect("one request was dispatched");
    assert_eq!(metadata.attempts, 1);
    assert_eq!(metadata.status, Some(429));
    assert_eq!(metadata.request_id, "paced-attempt");
}

#[tokio::test]
async fn credential_failure_before_dispatch_has_no_metadata() {
    let server = Server::new(vec![]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(FailingAfterFirst(AtomicUsize::new(1)))
        .build()
        .unwrap();
    let failure = client
        .call::<Value>(
            "memory.get",
            &json!({"memory_key":"key"}),
            CallOptions::default(),
        )
        .await
        .unwrap_err();
    assert!(failure.metadata.is_none());
}
