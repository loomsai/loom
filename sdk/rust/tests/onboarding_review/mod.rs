use super::*;
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};

fn capability(name: &str, role: &str) -> Value {
    json!({
        "name": name, "path": format!("/v1/{name}"), "mcp_tool": name,
        "mcp_tier": "core", "required_role": role, "budget_p99_ms": 100,
        "idempotent": false, "audit": false
    })
}

fn scoped_token(role: Value) -> String {
    let payload = json!({
        "org": "acme", "namespaces": ["eng", "ops"], "roles": ["writer"],
        "ns_roles": {"eng": role, "ops": "viewer"}
    });
    format!(
        "header.{}.signature",
        URL_SAFE_NO_PAD.encode(payload.to_string())
    )
}

#[tokio::test]
async fn invalid_namespace_roles_never_fall_back_to_flat_writer() {
    for role in [
        json!(20),
        json!(null),
        json!(false),
        json!([]),
        json!({}),
        json!("editor"),
    ] {
        let server = Server::new(vec![response(
            200,
            json!({"ops": [
                capability("memory.set", "writer"),
                capability("memory.get", "viewer")
            ]}),
            "",
        )]);
        let token = scoped_token(role.clone());
        let client = Client::builder("acme", "eng", "bot")
            .base_url(&server.url)
            .api_key(&token)
            .build()
            .unwrap();
        assert_eq!(client.can_call("memory.set").await.unwrap(), None, "{role}");
        let caps = client.permissions(Duration::ZERO).await.unwrap();
        assert_eq!(caps.role(Some("eng")), None, "{role}");
        assert_eq!(caps.can_call("memory.set", Some("eng")), None, "{role}");
        assert!(caps.callable(Some("eng")).is_empty(), "{role}");
        assert_eq!(caps.role(Some("ops")), Some("viewer"));
        assert_eq!(caps.can_call("memory.get", Some("ops")), Some(true));
        assert_eq!(caps.can_call("memory.set", Some("ops")), Some(false));
    }
}

#[tokio::test]
async fn an_entirely_invalid_role_map_keeps_its_authority() {
    let server = Server::new(vec![response(
        200,
        json!({"ops": [capability("memory.set", "writer")]}),
        "",
    )]);
    let payload = json!({
        "org": "acme", "namespaces": ["eng"], "roles": ["writer"],
        "ns_roles": {"eng": 20}
    });
    let token = format!(
        "header.{}.signature",
        URL_SAFE_NO_PAD.encode(payload.to_string())
    );
    let client = Client::builder("acme", "eng", "bot")
        .base_url(&server.url)
        .api_key(token)
        .build()
        .unwrap();
    assert_eq!(client.can_call("memory.set").await.unwrap(), None);
}

enum Advice {
    Guide,
    Mentor,
    Window,
}

async fn bounded_advice(advice: Advice, status: u16) {
    let server = Server::new(vec![response(
        status,
        json!({"detail": {"code": "OVERLOADED"}}),
        if status == 429 {
            "Retry-After: 12\r\n"
        } else {
            "Retry-After: 60\r\n"
        },
    )]);
    let client = server.client();
    let call = async {
        match advice {
            Advice::Guide => client
                .guide(clickhouse_loom::MentorGuideInputPart::Skill)
                .await
                .map(|_| ()),
            Advice::Mentor => client.mentor().await.map(|_| ()),
            Advice::Window => client.mentor_with_window(3600).await.map(|_| ()),
        }
    };
    let result = tokio::time::timeout(Duration::from_secs(11), call).await;
    assert!(result.is_ok(), "advice exceeded its whole-call time limit");
    assert!(matches!(result.unwrap(), Err(Error::Timeout)));
    let sent = server.request().await;
    assert!(sent.line.contains("mentor."));
}

#[tokio::test]
async fn guide_bounds_retry_waits() {
    bounded_advice(Advice::Guide, 503).await;
}

#[tokio::test]
async fn mentor_bounds_retry_waits() {
    bounded_advice(Advice::Mentor, 503).await;
}

#[tokio::test]
async fn mentor_window_bounds_pacing_waits() {
    bounded_advice(Advice::Window, 429).await;
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_advice_bounds_retry_waits() {
    let server = Server::new(vec![response(503, "{}", "")]);
    let mut retry = RetryPolicy::default();
    retry.max_attempts = 2;
    retry.backoff = Duration::from_secs(12);
    retry.backoff_max = Duration::from_secs(12);
    retry.backoff_jitter = 0.0;
    retry.respect_retry_after = false;
    let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .retry(retry)
        .build()
        .unwrap();
    let started = Instant::now();
    assert!(matches!(
        client.guide(clickhouse_loom::MentorGuideInputPart::Skill),
        Err(Error::Timeout)
    ));
    assert!(started.elapsed() < Duration::from_secs(11));
}
