use super::*;
use clickhouse_loom::{
    CallFailure, CallOptions, FileIngestOptions, IngestWaitOptions, Integer, KnowledgeIngestInput,
    KnowledgeIngestOptions, KnowledgeIngestStatusOutput, KnowledgeUploadOptions,
    KnowledgeUploadOutput,
};
use sha2::{Digest, Sha256};
use std::{error::Error as _, path::Path};

mod asynchronous;

#[cfg(unix)]
mod subprocess;

#[cfg(feature = "blocking")]
mod synchronous;

const BYTES: &[u8] = b"%PDF-1.7\n\x00\xff";
const URI: &str = "repo://notes #%.pdf";
const ECHO: &str =
    "X-Request-Id: final-attempt\r\nX-Schema-Version: schema-1\r\nServer-Timing: app;dur=12.5\r\n";

#[test]
fn upload_decodes_the_actual_service_route_response() {
    // Captured from the real upload route on a private migrated server.
    let fixture = include_str!("fixtures/upload-route.json");
    let output: KnowledgeUploadOutput = serde_json::from_str(fixture).unwrap();
    let expected: Value = serde_json::from_str(fixture).unwrap();
    assert_upload(&output, &expected);
    assert_eq!(serde_json::to_value(output).unwrap(), expected);
}

// Field sets come from upload_routes._store and models_knowledge, not Python SDK mocks.
fn upload(id: &str, namespace: &str) -> Value {
    json!({
        "upload_id": id,
        "namespace": namespace,
        "sha256": digest(BYTES),
        "size": BYTES.len(),
        "filename": "notes.pdf",
        "format": "pdf",
        "expires_at": "2030-01-02T03:04:05Z"
    })
}

fn job(id: &str, source_uri: &str, namespace: &str) -> Value {
    json!({
        "ingestion_id": id, "state": "pending",
        "source_uri": source_uri, "namespace": namespace
    })
}

fn status(id: &str, state: &str) -> Value {
    let published = matches!(state, "ready" | "partial");
    json!({
        "found": true,
        "ingestion_id": id,
        "source_uri": URI,
        "state": state,
        "stage": if published { "" } else { "parse" },
        "attempts": 2,
        "error_code": if state == "failed" { "revision_conflict" } else { "" },
        "error_message": if state == "failed" { "live revision changed" } else { "" },
        "format": "pdf",
        "coverage": {"unit": "page", "total": 3, "extracted": 2, "failed": 1, "lost": [3]},
        "warnings": ["page 3 unreadable"],
        "chunks": if published { 4 } else { 0 },
        "revision": if published { 7 } else { 0 },
        "expected_revision": 6,
        "filename": "notes.pdf",
        "retrieval": match state {
            "ready" | "partial" => "ready",
            "failed" => "failed",
            "cancelled" => "cancelled",
            _ => "pending",
        },
        "cancel_requested": state == "cancelled",
        "created_at": "2030-01-01T00:00:00Z",
        "updated_at": "2030-01-01T00:01:00Z"
    })
}

fn missing(id: &str) -> Value {
    // handle_knowledge_ingest_status constructs this model with defaults when absent.
    json!({
        "found": false, "ingestion_id": id, "source_uri": "", "state": "", "stage": "",
        "attempts": 0, "error_code": "", "error_message": "", "format": "",
        "coverage": null, "warnings": [], "chunks": 0, "revision": 0,
        "expected_revision": null, "filename": "", "retrieval": "",
        "cancel_requested": false, "created_at": null, "updated_at": null
    })
}

fn digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn assert_upload(output: &KnowledgeUploadOutput, expected: &Value) {
    assert_eq!(output.upload_id, expected["upload_id"].as_str().unwrap());
    assert_eq!(output.namespace, expected["namespace"].as_str().unwrap());
    assert_eq!(output.sha256, expected["sha256"].as_str().unwrap());
    assert_eq!(
        serde_json::to_value(&output.size).unwrap(),
        expected["size"]
    );
    assert_eq!(output.filename, expected["filename"].as_str().unwrap());
    assert_eq!(output.format, expected["format"].as_str().unwrap());
    assert_eq!(output.expires_at, expected["expires_at"].as_str().unwrap());
}

fn assert_status(output: &KnowledgeIngestStatusOutput, expected: &Value) {
    assert_eq!(serde_json::to_value(output).unwrap(), *expected);
}

fn query(request: &Request) -> (String, HashMap<String, String>) {
    let target = request.line.split_whitespace().nth(1).unwrap();
    let url = reqwest::Url::parse(&format!("http://fixture{target}")).unwrap();
    (
        url.path().to_owned(),
        url.query_pairs().into_owned().collect(),
    )
}

fn assert_upload_request(request: &Request, namespace: &str, filename: &str, mime: &str) {
    assert!(request.line.starts_with("POST "));
    let (path, query) = query(request);
    assert_eq!(path, "/v1/knowledge.upload");
    assert_eq!(query.get("org").map(String::as_str), Some("org"));
    assert_eq!(query.get("namespace").map(String::as_str), Some(namespace));
    assert_eq!(query.get("filename").map(String::as_str), Some(filename));
    assert_eq!(query.get("sha256"), Some(&digest(BYTES)));
    assert_eq!(
        query.get("content_type").map(String::as_str).unwrap_or(""),
        mime
    );
    for key in query.keys() {
        assert!(
            ["org", "namespace", "filename", "content_type", "sha256"].contains(&key.as_str()),
            "{key}"
        );
    }
    assert_eq!(request.headers["content-type"], "application/octet-stream");
    assert!(request.headers["x-loom-sdk"].starts_with("loom-rust/"));
    assert!(request.headers["x-loom-runtime"].starts_with("rust "));
    assert!(!request.headers.contains_key("idempotency-key"));
    assert_eq!(request.raw, BYTES);
}

fn assert_download_request(request: &Request, namespace: &str) {
    assert!(request.line.starts_with("GET "));
    let (path, query) = query(request);
    assert_eq!(path, "/v1/knowledge.download");
    assert_eq!(
        query,
        HashMap::from([
            ("org".into(), "org".into()),
            ("namespace".into(), namespace.into()),
            ("source_uri".into(), URI.into()),
        ])
    );
    assert!(request.raw.is_empty());
    assert!(!request.headers.contains_key("idempotency-key"));
}

fn assert_identity(request: &Request, namespace: &str, session: &str) {
    assert_eq!(request.body["org"], "org");
    assert_eq!(request.body["namespace"], namespace);
    assert_eq!(request.body["agent"], "bot");
    assert_eq!(request.body["session_id"], session);
}

fn assert_status_request(request: &Request, id: &str, namespace: &str) {
    assert_eq!(request.line, "POST /v1/knowledge.ingest_status HTTP/1.1");
    assert_eq!(
        request.body,
        json!({"org": "org", "namespace": namespace, "ingestion_id": id})
    );
}

fn file(dir: &tempfile::TempDir, name: &str) -> std::path::PathBuf {
    let path = dir.path().join(name);
    std::fs::write(&path, BYTES).unwrap();
    path
}

fn raw_uri(path: &Path) -> String {
    let resolved = std::fs::canonicalize(path).unwrap();
    let text = resolved.to_str().unwrap();
    #[cfg(windows)]
    let text = if path.to_str().unwrap().starts_with(r"\\?\") {
        text.to_owned()
    } else if let Some(unc) = text.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{unc}")
    } else {
        text.strip_prefix(r"\\?\").unwrap_or(text).to_owned()
    };
    format!("file://{text}")
}

#[cfg(unix)]
fn run_in_subprocess(test: &str, marker: &str) -> bool {
    if std::env::var_os(marker).as_deref() == Some(std::ffi::OsStr::new(test)) {
        return false;
    }
    let (output, timed_out) = subprocess::run(test, marker, "", Duration::from_secs(10));
    assert!(
        !timed_out && output.status.success(),
        "child test {test} failed (deadline exceeded: {timed_out}): {}\nstdout:\n{}\nstderr:\n{}",
        output.status,
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(
        String::from_utf8_lossy(&output.stdout).contains("1 passed"),
        "child did not run {test}:\n{}",
        String::from_utf8_lossy(&output.stdout)
    );
    true
}

#[cfg(unix)]
struct RestoreCwd(std::path::PathBuf);

#[cfg(unix)]
impl RestoreCwd {
    fn enter(path: &Path) -> Self {
        let original = std::env::current_dir().unwrap();
        std::env::set_current_dir(path).unwrap();
        Self(original)
    }
}

#[cfg(unix)]
impl Drop for RestoreCwd {
    fn drop(&mut self) {
        std::env::set_current_dir(&self.0).expect("restore child CWD before fixture cleanup");
    }
}

#[cfg(windows)]
#[test]
fn raw_uri_strips_only_implicit_verbatim_prefixes() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    let explicit = std::fs::canonicalize(&path).unwrap();
    let text = explicit.to_str().unwrap();
    let normal = if let Some(unc) = text.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{unc}")
    } else {
        text.strip_prefix(r"\\?\").unwrap().to_owned()
    };
    assert_eq!(raw_uri(Path::new(&normal)), format!("file://{normal}"));
    assert_eq!(raw_uri(&explicit), format!("file://{text}"));
}

fn configured_file() -> FileIngestOptions {
    configured_content().source_uri(URI).title("Title")
}

fn configured_content() -> FileIngestOptions {
    FileIngestOptions::default()
        .description("Description")
        .tags(["rfc", "pdf"])
        .metadata(HashMap::from([
            ("nested".into(), json!({"null": null, "array": [1, true]})),
            ("private_marker".into(), json!("do-not-display")),
        ]))
        .source_link("https://example.com/rfc.pdf")
        .source_modified_at("2030-01-01T09:00:00+00:00")
        .source_class("imported")
        .expected_revision(6)
        .allow_partial(true)
        .options(
            KnowledgeIngestOptions::new()
                .format("pdf")
                .encoding("utf-16")
                .sql_dialect("clickhouse"),
        )
        .timeout(Duration::ZERO)
}

fn assert_defaults(request: &Request, source_uri: &str, title: &str) {
    assert_eq!(request.line, "POST /v1/knowledge.ingest HTTP/1.1");
    assert_eq!(request.body["source_uri"], source_uri);
    assert_eq!(request.body["title"], title);
    let get = |key: &str, default: Value| request.body.get(key).cloned().unwrap_or(default);
    assert_eq!(get("description", json!("")), "");
    assert_eq!(get("tags", json!([])), json!([]));
    assert_eq!(get("metadata", json!({})), json!({}));
    assert_eq!(get("expected_revision", Value::Null), Value::Null);
    assert_eq!(get("allow_partial", json!(false)), false);
    let options = get("options", json!({}));
    for key in ["format", "encoding", "sql_dialect"] {
        assert_eq!(options.get(key).cloned().unwrap_or(json!("")), "");
    }
    for key in ["source_link", "source_modified_at", "source_class"] {
        assert!(request.body.get(key).is_none(), "{key}");
    }
}

fn assert_configured(request: &Request, source_uri: &str, title: &str) {
    assert_eq!(request.line, "POST /v1/knowledge.ingest HTTP/1.1");
    assert_eq!(request.body["upload_id"], "up");
    assert_eq!(request.body["source_uri"], source_uri);
    assert_eq!(request.body["title"], title);
    assert_eq!(request.body["description"], "Description");
    assert_eq!(request.body["tags"], json!(["rfc", "pdf"]));
    assert_eq!(
        request.body["metadata"],
        json!({"nested": {"null": null, "array": [1, true]}, "private_marker": "do-not-display"})
    );
    assert_eq!(request.body["source_link"], "https://example.com/rfc.pdf");
    assert_eq!(
        request.body["source_modified_at"],
        "2030-01-01T09:00:00+00:00"
    );
    assert_eq!(request.body["source_class"], "imported");
    assert_eq!(request.body["expected_revision"], 6);
    assert_eq!(request.body["allow_partial"], true);
    assert_eq!(
        request.body["options"],
        json!({"format": "pdf", "encoding": "utf-16", "sql_dialect": "clickhouse"})
    );
}

fn refused(status: u16, code: &str, retryable: Option<bool>) -> String {
    let mut detail = json!({"code": code, "message": "fixture failure", "category": "dependency"});
    if let Some(retryable) = retryable {
        detail["retryable"] = json!(retryable);
    }
    response(status, json!({"detail": detail}), ECHO)
}

fn underlying(error: &Error) -> &Error {
    if error.ingest_context().is_some() {
        error.source().unwrap().downcast_ref::<Error>().unwrap()
    } else {
        error
    }
}

fn assert_failure(failure: &CallFailure, phase: &str, has_upload: bool, id: Option<&str>) {
    let context = failure.error.ingest_context().unwrap();
    assert_eq!(context.phase, phase);
    assert_eq!(context.upload.is_some(), has_upload);
    assert_eq!(context.prepared_ingest.is_some(), has_upload);
    assert_eq!(context.ingestion_id.as_deref(), id);
    let source = underlying(&failure.error);
    assert!(source.ingest_context().is_none());
    assert_eq!(failure.error.category(), source.category());
    assert_eq!(failure.error.retryable(), source.retryable());
    assert!(!failure.error.to_string().contains("do-not-display"));
    if let Some(id) = id {
        assert!(failure.error.to_string().contains(id));
    }
}

async fn no_request(server: &Server) {
    assert!(
        tokio::time::timeout(Duration::from_millis(100), server.request())
            .await
            .is_err()
    );
}

struct Provider {
    replacement: &'static str,
    refreshes: Arc<std::sync::atomic::AtomicUsize>,
}

impl clickhouse_loom::CredentialProvider for Provider {
    fn token(&self) -> clickhouse_loom::CredentialFuture<'_> {
        Box::pin(async { Ok("old-token".into()) })
    }
    fn refresh<'a>(&'a self, rejected: &'a str) -> clickhouse_loom::CredentialFuture<'a> {
        assert_eq!(rejected, "old-token");
        self.refreshes.fetch_add(1, Ordering::SeqCst);
        Box::pin(async { Ok(self.replacement.into()) })
    }
}

#[test]
fn errors_and_recovery_payloads_keep_send_sync() {
    fn send_sync<T: Send + Sync>() {}
    send_sync::<Error>();
    send_sync::<CallFailure>();
    send_sync::<clickhouse_loom::IngestContext>();
    send_sync::<KnowledgeUploadOutput>();
    send_sync::<FileIngestOptions>();
    send_sync::<IngestWaitOptions>();
}
