use super::*;
use clickhouse_loom::{CallOptions, ProbeRequest};

fn capability(name: &str, fields: &[&str]) -> Value {
    json!({
        "name": name,
        "path": format!("/v1/{name}"),
        "mcp_tool": format!("loom_{}", name.replace('.', "_")),
        "mcp_tier": "core",
        "required_role": "reader",
        "budget_p99_ms": 100,
        "idempotent": false,
        "audit": false,
        "request_fields": fields,
        "response_fields": ["response_only"]
    })
}

fn capabilities() -> Value {
    json!({
        "build_commit": "build",
        "schema_version": "schema",
        "ops": [
            capability("future.z", &[]),
            capability("memory.set", &["value"]),
            capability("future.a", &[]),
            capability("future.z", &[]),
            capability("memory.set", &["value", "tags"])
        ]
    })
}

fn needs() -> ProbeRequest {
    ProbeRequest::new()
        .ops(["memory.ask", "memory.set", "memory.ask", "memory.search"])
        .fields(
            "memory.set",
            ["tags", "response_only", "missing", "missing"],
        )
        .fields("memory.ask", ["question", "question"])
        .fields("memory.search", Vec::<String>::new())
}

fn check_report(report: &clickhouse_loom::ProbeReport) {
    assert!(!report.ok);
    assert_eq!(report.build_commit, "build");
    assert_eq!(report.schema_version, "schema");
    assert_eq!(
        report.missing_ops,
        ["memory.ask", "memory.ask", "memory.search"]
    );
    assert_eq!(
        report.missing_fields["memory.set"],
        ["response_only", "missing", "missing"]
    );
    assert_eq!(
        report.missing_fields["memory.ask"],
        ["question", "question"]
    );
    assert_eq!(report.missing_fields.len(), 2);
    assert_eq!(report.unknown_to_sdk, ["future.a", "future.z"]);
}

#[tokio::test]
async fn missing_capabilities_are_reported_with_options_and_metadata() {
    let server = Server::new(vec![response(
        200,
        capabilities(),
        "X-Request-Id: echoed\r\nX-Schema-Version: header-schema\r\n",
    )]);
    let result = server
        .client()
        .probe_with_options(needs(), CallOptions::default().request_id("probe-id"))
        .await
        .unwrap();
    check_report(&result.data);
    assert_eq!(result.metadata.sent_request_id, "probe-id");
    assert_eq!(result.metadata.request_id, "echoed");
    assert_eq!(
        result.metadata.schema_version.as_deref(),
        Some("header-schema")
    );
    assert_eq!(result.metadata.status, Some(200));
    assert_eq!(result.metadata.attempts, 1);
    let request = server.request().await;
    assert_eq!(request.line, "POST /v1/ops.capabilities HTTP/1.1");
    assert_eq!(request.headers["x-request-id"], "probe-id");
    assert_eq!(request.body, json!({"org": "org"}));
}

#[tokio::test]
async fn each_probe_fetches_fresh_capabilities() {
    let server = Server::new(vec![
        response(200, capabilities(), ""),
        response(200, json!({}), ""),
        response(200, capabilities(), ""),
    ]);
    let client = server.client();
    let first = client
        .probe(
            ProbeRequest::new()
                .ops(["memory.set"])
                .fields("memory.set", ["tags"]),
        )
        .await
        .unwrap();
    assert!(first.ok);
    assert_eq!(first.unknown_to_sdk, ["future.a", "future.z"]);
    let second = client
        .probe(ProbeRequest::new().ops(["memory.set"]))
        .await
        .unwrap();
    assert!(!second.ok);
    assert_eq!(second.missing_ops, ["memory.set"]);
    assert!(second.unknown_to_sdk.is_empty());
    let empty = client.probe(ProbeRequest::default()).await.unwrap();
    assert!(empty.ok);
    for _ in 0..3 {
        assert_eq!(
            server.request().await.line,
            "POST /v1/ops.capabilities HTTP/1.1"
        );
    }
}

#[tokio::test]
async fn fields_alone_can_make_a_probe_unsatisfied() {
    let server = Server::new(vec![response(200, json!({}), "")]);
    let report = server
        .client()
        .probe(ProbeRequest::new().fields("memory.set", ["value"]))
        .await
        .unwrap();
    assert!(!report.ok);
    assert!(report.missing_ops.is_empty());
    assert_eq!(report.missing_fields["memory.set"], ["value"]);
}

#[tokio::test]
async fn http_and_decode_errors_propagate_instead_of_becoming_mismatches() {
    let server = Server::new(vec![
        response(403, json!({"detail": "denied"}), "X-Request-Id: denied\r\n"),
        response(200, json!({"ops": [{"name": "memory.set"}]}), ""),
    ]);
    let client = server.client();
    let failure = client
        .probe_with_options(ProbeRequest::new(), CallOptions::default())
        .await
        .unwrap_err();
    assert!(matches!(failure.error, Error::Api(ref error) if error.status == 403));
    assert_eq!(failure.metadata.as_ref().unwrap().request_id, "denied");
    assert!(matches!(
        client.probe(ProbeRequest::new()).await.unwrap_err(),
        Error::Protocol { status: 200, .. }
    ));
}

#[tokio::test]
async fn probe_retries_follow_per_call_options() {
    let server = Server::new(vec![
        response(503, json!({"detail": "busy"}), ""),
        response(200, capabilities(), ""),
    ]);
    let mut retry = RetryPolicy::default();
    retry.max_attempts = 2;
    retry.backoff = Duration::ZERO;
    retry.backoff_jitter = 0.0;
    let result = server
        .client()
        .probe_with_options(needs(), CallOptions::default().retry(retry))
        .await
        .unwrap();
    check_report(&result.data);
    assert_eq!(result.metadata.attempts, 2);
    let first = server.request().await;
    let second = server.request().await;
    assert_eq!(first.body, second.body);
    assert_eq!(
        first.headers["x-request-id"],
        second.headers["x-request-id"]
    );
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_probe_matches_async_and_retains_metadata() {
    let server = Server::new(vec![
        response(200, capabilities(), "X-Request-Id: echoed\r\n"),
        response(200, json!({}), ""),
        response(403, json!({"detail": "denied"}), ""),
    ]);
    let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .build()
        .unwrap();
    let result = client
        .probe_with_options(needs(), CallOptions::default().request_id("blocking-probe"))
        .unwrap();
    check_report(&result.data);
    assert_eq!(result.metadata.sent_request_id, "blocking-probe");
    assert_eq!(result.metadata.request_id, "echoed");
    let empty = client.probe(ProbeRequest::new()).unwrap();
    assert!(empty.ok);
    assert!(empty.unknown_to_sdk.is_empty());
    assert!(matches!(
        client.probe(ProbeRequest::new()).unwrap_err(),
        Error::Api(ref error) if error.status == 403
    ));
}

#[tokio::test]
async fn probe_connection_failures_and_invalid_options_keep_their_error_types() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    drop(listener);
    let client = Client::builder("org", "ns", "bot")
        .base_url(url)
        .api_key("")
        .retry(RetryPolicy::disabled())
        .build()
        .unwrap();
    let failure = client
        .probe_with_options(ProbeRequest::new(), CallOptions::default())
        .await
        .unwrap_err();
    assert!(matches!(failure.error, Error::Transport(_)));
    let metadata = failure.metadata.unwrap();
    assert_eq!(metadata.attempts, 1);
    assert_eq!(metadata.status, None);
    let invalid = client
        .probe_with_options(
            ProbeRequest::new(),
            CallOptions::default().timeout(Duration::ZERO),
        )
        .await
        .unwrap_err();
    assert!(matches!(invalid.error, Error::Input(_)));
    assert!(invalid.metadata.is_none());
}

#[cfg(feature = "blocking")]
#[tokio::test]
async fn blocking_probe_refuses_calls_inside_tokio() {
    let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .base_url("http://127.0.0.1:1")
        .api_key("")
        .build()
        .unwrap();
    assert!(matches!(
        client.probe(ProbeRequest::new()).unwrap_err(),
        Error::Configuration(_)
    ));
    let failure = client
        .probe_with_options(ProbeRequest::new(), CallOptions::default())
        .unwrap_err();
    assert!(matches!(failure.error, Error::Configuration(_)));
    assert!(failure.metadata.is_none());
}

fn served(role: &str, name: &str) -> Value {
    let mut op = capability(name, &[]);
    op["required_role"] = json!(role);
    op
}

fn served_roles() -> Value {
    json!({
        "build_commit": "build",
        "schema_version": "schema",
        "ops": [
            served("writer", "memory.set"),
            served("Viewer", "memory.get"),
            served("org_admin", "namespace.delete"),
            served("Reader", "future.op"),
            served("", "future.blank")
        ]
    })
}

/// A JWT whose payload names org `acme` and one scoped role, `viewer` on `eng`.
const TOKEN: &str = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzYTpib3QiLCJvcmciOiJhY21lIiwibmFtZXNwYWNlcyI6WyJlbmciLCJvcHMiXSwicm9sZXMiOlsiV1JJVEVSIiwiV3JpdGVyIl0sIm5zX3JvbGVzIjp7ImVuZyI6IlZpZXdlciJ9LCJleHAiOjQxMDI0NDQ4MDB9.c2lnbmF0dXJl";

fn with_token(server: &Server, token: &str) -> Client {
    Client::builder("acme", "eng", "bot")
        .base_url(&server.url)
        .api_key(token)
        .build()
        .unwrap()
}

#[tokio::test]
async fn can_call_compares_the_served_role_with_the_token() {
    let server = Server::new(vec![
        response(200, served_roles(), ""),
        response(200, served_roles(), ""),
        response(200, "{}", ""),
    ]);
    let client = with_token(&server, TOKEN);
    assert_eq!(
        client.token_claims().map(|claims| claims.org),
        Some(Some("acme".into()))
    );
    let clone = client.clone();
    let (write, read) = tokio::join!(client.can_call("memory.set"), clone.can_call("memory.get"));
    assert_eq!(write.unwrap(), Some(false));
    assert_eq!(read.unwrap(), Some(true));
    assert_eq!(client.can_call("namespace.delete").await.unwrap(), None);
    for unknown in ["future.op", "future.blank", "memory.search"] {
        assert_eq!(client.can_call(unknown).await.unwrap(), None, "{unknown}");
    }
    // One fetch answered every question for a minute.
    assert!(server.request().await.line.contains("ops.capabilities"));
    assert!(
        tokio::time::timeout(Duration::from_millis(300), server.request())
            .await
            .is_err()
    );

    // A zero age fetches again; the snapshot keeps what the server said.
    let caps = client.permissions(Duration::ZERO).await.unwrap();
    assert!(server.request().await.line.contains("ops.capabilities"));
    assert_eq!(caps.build_commit, "build");
    assert_eq!(caps.schema_version, "schema");
    assert!(caps.has("memory.set") && !caps.has("memory.search"));
    assert_eq!(caps.ops()["memory.set"].required_role, "writer");
    assert_eq!(caps.required_role("future.op"), Some("reader"));
    assert_eq!(caps.required_role("future.blank"), None);
    assert_eq!(caps.required_role("memory.search"), None);
    assert_eq!(caps.role(Some("eng")), Some("viewer"));
    assert_eq!(caps.role(Some("ops")), None);
    assert_eq!(caps.role(None), None);
    assert_eq!(caps.callable(Some("eng")), ["memory.get"]);
    assert_eq!(caps.can_call("memory.set", None), None);
}

#[tokio::test]
async fn namespace_write_scope_is_not_used_for_org_authorized_operations() {
    use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};

    let payload =
        br#"{"org":"acme","namespaces":["eng","ops"],"roles":["org_admin"],"ns_write":["ops"]}"#;
    let token = format!("header.{}.signature", URL_SAFE_NO_PAD.encode(payload));
    let server = Server::new(vec![
        response(
            200,
            json!({
                "ops": [
                    served("org_admin", "extraction_policy.get"),
                    served("viewer", "mentor.guide"),
                    served("viewer", "future.op"),
                    served("writer", "memory.set"),
                    served("viewer", "memory.get")
                ]
            }),
            "",
        ),
        response(200, "{}", ""),
    ]);
    let client = with_token(&server, &token);
    assert_eq!(
        client.can_call("extraction_policy.get").await.unwrap(),
        None
    );
    assert_eq!(client.can_call("memory.set").await.unwrap(), Some(false));
    assert_eq!(client.can_call("memory.get").await.unwrap(), Some(true));
    let caps = client.permissions(Duration::from_secs(60)).await.unwrap();
    assert_eq!(caps.can_call("extraction_policy.get", Some("eng")), None);
    assert_eq!(caps.can_call("extraction_policy.get", Some("ops")), None);
    assert_eq!(caps.callable(Some("eng")), ["memory.get"]);
    assert_eq!(caps.callable(Some("ops")), ["memory.get", "memory.set"]);
}

#[tokio::test]
async fn can_call_does_not_apply_claims_to_another_org_or_namespace() {
    let server = Server::new(vec![response(200, served_roles(), "")]);
    for (org, namespace) in [("other", "eng"), ("", "eng"), ("acme", "ops")] {
        let client = Client::builder(org, namespace, "bot")
            .base_url(&server.url)
            .api_key(TOKEN)
            .build()
            .unwrap();
        assert_eq!(client.can_call("memory.get").await.unwrap(), None);
    }
    assert!(
        tokio::time::timeout(Duration::from_millis(300), server.request())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn a_token_that_is_not_a_jwt_cannot_tell() {
    let server = Server::new(vec![
        response(200, served_roles(), ""),
        response(200, served_roles(), ""),
        response(200, "{}", ""),
    ]);
    let client = with_token(&server, "opaque-secret");
    assert!(client.token_claims().is_none());
    assert_eq!(client.can_call("memory.set").await.unwrap(), None);
    let caps = client.permissions(Duration::ZERO).await.unwrap();
    assert!(caps.claims.is_none());
    assert_eq!(caps.callable(None), Vec::<String>::new());
    assert!(caps.has("memory.set"));

    let server = Server::new(vec![response(200, served_roles(), "")]);
    let client = Client::builder("org", "eng", "bot")
        .base_url(&server.url)
        .api_key("")
        .build()
        .unwrap();
    assert!(client.token_claims().is_none());
    assert_eq!(client.can_call("memory.get").await.unwrap(), None);
}

#[tokio::test]
async fn a_failed_fetch_is_an_error_and_is_not_cached() {
    let server = Server::new(vec![
        response(503, json!({"detail": {"code": "OVERLOADED"}}), ""),
        response(200, served_roles(), ""),
        response(200, "{}", ""),
    ]);
    let client = Client::builder("acme", "eng", "bot")
        .base_url(&server.url)
        .api_key(TOKEN)
        .retry(RetryPolicy::disabled())
        .build()
        .unwrap();
    assert!(matches!(
        client.permissions(Duration::ZERO).await.unwrap_err(),
        Error::Api(ref error) if error.status == 503
    ));
    assert_eq!(client.can_call("memory.get").await.unwrap(), Some(true));
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_permissions_follow_the_async_rules() {
    let server = Server::new(vec![
        response(200, served_roles(), ""),
        response(200, served_roles(), ""),
        response(200, "{}", ""),
    ]);
    let client = clickhouse_loom::blocking::Client::builder("acme", "eng", "bot")
        .base_url(&server.url)
        .api_key(TOKEN)
        .build()
        .unwrap();
    assert_eq!(
        client.token_claims().and_then(|c| c.org),
        Some("acme".into())
    );
    assert_eq!(client.can_call("memory.set").unwrap(), Some(false));
    let caps = client.permissions(Duration::ZERO).unwrap();
    assert_eq!(caps.callable(Some("eng")), ["memory.get"]);
    assert_eq!(client.can_call("memory.get").unwrap(), Some(true));
}
