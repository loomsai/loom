use super::*;
use clickhouse_loom::blocking;

fn request(server: &Server) -> Request {
    runtime().block_on(server.request())
}

fn runtime() -> tokio::runtime::Runtime {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
}

fn quiet(server: &Server) {
    runtime().block_on(no_request(server));
}

fn client(server: &Server) -> blocking::Client {
    blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("writer-token")
        .session_id("session")
        .build()
        .unwrap()
}

#[cfg(unix)]
#[test]
fn blocking_failed_traversal_is_rejected_before_upload() {
    let dir = tempfile::tempdir().unwrap();
    let valid = file(&dir, "valid.pdf");
    for path in [
        dir.path().join("missing/../valid.pdf"),
        valid.join("../valid.pdf"),
    ] {
        assert!(std::fs::metadata(&path).is_err());
        let server = Server::new(vec![
            response(201, upload("up", "ns"), ""),
            response(200, job("job", &raw_uri(&valid), "ns"), ""),
        ]);
        let failure = client(&server)
            .knowledge_start_file_ingest(&path)
            .unwrap_err();
        assert!(matches!(underlying(&failure), Error::FileIo(_)));
        assert!(failure.ingest_context().unwrap().upload.is_none());
        quiet(&server);
    }
}

#[test]
fn all_ten_blocking_methods_use_shared_contracts_and_final_attempt_metadata() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.multi.pdf");
    let default_uri = raw_uri(&path);
    let expected_upload = upload("up", "ns");
    let server = Server::new(vec![
        response(201, &expected_upload, ECHO),
        response(201, &expected_upload, ECHO),
        response(200, "%PDF\0binary\r\n", ""),
        response(200, "# Markdown\n", ECHO),
        response(201, &expected_upload, ""),
        response(200, job("default-start", &default_uri, "ns"), ECHO),
        response(201, &expected_upload, ""),
        response(200, job("options-start", URI, "ns"), ECHO),
        response(201, &expected_upload, ""),
        response(200, job("default-file", &default_uri, "ns"), ""),
        response(200, status("default-file", "ready"), ECHO),
        response(201, &expected_upload, ""),
        response(200, job("options-file", URI, "ns"), ""),
        response(200, status("options-file", "partial"), ECHO),
        response(200, status("default-wait", "ready"), ECHO),
        response(200, status("options-wait", "failed"), ECHO),
    ]);
    let client = client(&server);
    assert_upload(
        &client
            .knowledge_upload(BYTES.to_vec(), "notes.pdf")
            .unwrap(),
        &expected_upload,
    );
    let uploaded = client
        .knowledge_upload_with_options(
            BYTES.to_vec(),
            "notes.pdf",
            KnowledgeUploadOptions::default().content_type("application/pdf"),
        )
        .unwrap();
    assert_upload(&uploaded.data, &expected_upload);
    assert_eq!(uploaded.metadata.status, Some(201));
    assert_eq!(uploaded.metadata.request_id, "final-attempt");
    assert_eq!(uploaded.metadata.attempts, 1);
    assert_eq!(client.knowledge_download(URI).unwrap(), b"%PDF\0binary\r\n");
    let downloaded = client
        .knowledge_download_with_options(
            URI,
            CallOptions::default()
                .timeout(Duration::from_secs(2))
                .request_id("download-1"),
        )
        .unwrap();
    assert_eq!(downloaded.data, b"# Markdown\n");
    assert_eq!(downloaded.metadata.sent_request_id, "download-1");
    assert_eq!(downloaded.metadata.request_id, "final-attempt");
    assert_eq!(
        client
            .knowledge_start_file_ingest(&path)
            .unwrap()
            .ingestion_id,
        "default-start"
    );
    let started = client
        .knowledge_start_file_ingest_with_options(&path, configured_file())
        .unwrap();
    assert_eq!(started.data.ingestion_id, "options-start");
    assert_eq!(started.metadata.request_id, "final-attempt");
    assert_status(
        &client.knowledge_ingest_file(&path).unwrap(),
        &status("default-file", "ready"),
    );
    let ingested = client
        .knowledge_ingest_file_with_options(&path, configured_file())
        .unwrap();
    assert_status(&ingested.data, &status("options-file", "partial"));
    assert_eq!(ingested.metadata.attempts, 1);
    assert_status(
        &client.knowledge_wait_for_ingest("default-wait").unwrap(),
        &status("default-wait", "ready"),
    );
    let waited = client
        .knowledge_wait_for_ingest_with_options(
            "options-wait",
            IngestWaitOptions::default().timeout(Duration::ZERO),
        )
        .unwrap();
    assert_status(&waited.data, &status("options-wait", "failed"));
    assert_eq!(waited.metadata.request_id, "final-attempt");
    assert_upload_request(&request(&server), "ns", "notes.pdf", "");
    assert_upload_request(&request(&server), "ns", "notes.pdf", "application/pdf");
    assert_download_request(&request(&server), "ns");
    assert_download_request(&request(&server), "ns");
    for (customized, id, waits) in [
        (false, "default-start", false),
        (true, "options-start", false),
        (false, "default-file", true),
        (true, "options-file", true),
    ] {
        assert_upload_request(&request(&server), "ns", "notes.multi.pdf", "");
        let submitted = request(&server);
        assert_identity(&submitted, "ns", "session");
        if customized {
            assert_configured(&submitted, URI, "Title");
        } else {
            assert_defaults(&submitted, &default_uri, "notes.multi");
        }
        if waits {
            assert_status_request(&request(&server), id, "ns");
        }
    }
    assert_status_request(&request(&server), "default-wait", "ns");
    assert_status_request(&request(&server), "options-wait", "ns");
}

#[test]
fn blocking_scope_revision_and_download_options_fail_before_http() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    let server = Server::new(vec![routes::unused_response()]);
    for (org, namespace) in [("", "ns"), ("org", ""), (" \t", "ns"), ("org", "\u{2003}")] {
        let client = blocking::Client::builder(org, namespace, "bot")
            .base_url(&server.url)
            .api_key("opaque-token")
            .build()
            .unwrap();
        for error in [
            client
                .knowledge_upload(BYTES.to_vec(), "notes.pdf")
                .unwrap_err(),
            client.knowledge_download(URI).unwrap_err(),
            client.knowledge_start_file_ingest(&path).unwrap_err(),
            client.knowledge_ingest_file(&path).unwrap_err(),
        ] {
            assert!(matches!(underlying(&error), Error::Input(_)));
        }
    }
    let client = client(&server);
    let negative: Integer =
        serde_json::from_str("-184467440737095516160000000000000000000").unwrap();
    let failure = client
        .knowledge_start_file_ingest_with_options(
            &path,
            FileIngestOptions::default().expected_revision(negative),
        )
        .unwrap_err();
    assert!(matches!(underlying(&failure.error), Error::Input(_)));
    assert!(failure.metadata.is_none());
    for options in [
        CallOptions::default().retry(RetryPolicy::disabled()),
        CallOptions::default().idempotency_key("unsupported"),
    ] {
        let failure = client
            .knowledge_download_with_options(URI, options)
            .unwrap_err();
        assert!(matches!(underlying(&failure.error), Error::Input(_)));
        assert!(failure.metadata.is_none());
    }
    quiet(&server);
}

#[test]
fn blocking_terminals_not_found_timeout_and_zero_poll_keep_contracts() {
    for expected in [
        status("job", "ready"),
        status("job", "partial"),
        status("job", "failed"),
        status("job", "cancelled"),
        missing("job"),
    ] {
        let server = Server::new(vec![
            response(200, &expected, ECHO),
            routes::unused_response(),
        ]);
        let result = client(&server)
            .knowledge_wait_for_ingest_with_options(
                "job",
                IngestWaitOptions::default().timeout(Duration::ZERO),
            )
            .unwrap();
        assert_status(&result.data, &expected);
        assert_eq!(result.metadata.attempts, 1);
        assert_status_request(&request(&server), "job", "ns");
        quiet(&server);
    }
    for state in ["processing", "future-state"] {
        let server = Server::new(vec![
            response(200, status("job", state), ECHO),
            routes::unused_response(),
        ]);
        let failure = client(&server)
            .knowledge_wait_for_ingest_with_options(
                "job",
                IngestWaitOptions::default().timeout(Duration::ZERO),
            )
            .unwrap_err();
        assert_failure(&failure, "wait", false, Some("job"));
        assert!(matches!(underlying(&failure.error), Error::Timeout));
        assert_status(
            failure
                .error
                .ingest_context()
                .unwrap()
                .last_status
                .as_deref()
                .unwrap(),
            &status("job", state),
        );
        assert_eq!(failure.metadata.unwrap().request_id, "final-attempt");
        request(&server);
        quiet(&server);
    }
    let server = Server::new(vec![routes::unused_response()]);
    let failure = client(&server)
        .knowledge_wait_for_ingest_with_options(
            "job",
            IngestWaitOptions::default().poll_interval(Duration::ZERO),
        )
        .unwrap_err();
    assert!(matches!(underlying(&failure.error), Error::Input(_)));
    assert!(failure.metadata.is_none());
    quiet(&server);
}

#[test]
fn blocking_wait_uses_full_sleep_and_allows_slow_ready_after_timeout() {
    let server = Server::new(vec![
        response(200, status("job", "pending"), ""),
        response(200, status("job", "processing"), ECHO),
    ]);
    let started = Instant::now();
    let failure = client(&server)
        .knowledge_wait_for_ingest_with_options(
            "job",
            IngestWaitOptions::default()
                .timeout(Duration::from_millis(100))
                .poll_interval(Duration::from_millis(200)),
        )
        .unwrap_err();
    assert!(matches!(underlying(&failure.error), Error::Timeout));
    assert!(started.elapsed() >= Duration::from_millis(200));
    for _ in 0..2 {
        request(&server);
    }
    let server = Server::new(vec![format!(
        "delayed:{}",
        response(200, status("job", "ready"), "")
    )]);
    assert_eq!(
        client(&server)
            .knowledge_wait_for_ingest_with_options(
                "job",
                IngestWaitOptions::default().timeout(Duration::from_millis(1)),
            )
            .unwrap()
            .data
            .state,
        "ready"
    );
    request(&server);
}

#[test]
fn blocking_flow_failures_keep_metadata_and_original_sources() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    let server = Server::new(vec![routes::unused_response()]);
    let failure = client(&server)
        .knowledge_start_file_ingest_with_options(
            dir.path().join("absent.pdf"),
            FileIngestOptions::default(),
        )
        .unwrap_err();
    assert_eq!(failure.error.ingest_context().unwrap().phase, "prepare");
    assert_eq!(failure.error.category(), ErrorCategory::Dependency);
    assert!(!failure.error.retryable());
    assert!(underlying(&failure.error)
        .source()
        .unwrap()
        .is::<std::io::Error>());
    assert!(failure.metadata.is_none());
    quiet(&server);

    for phase in ["upload", "submit", "wait"] {
        let mut responses = Vec::new();
        if phase != "upload" {
            responses.push(response(201, upload("up", "ns"), ""));
        }
        if phase == "wait" {
            responses.push(response(200, job("job", URI, "ns"), ""));
        }
        responses.push(refused(503, "OVERLOADED", Some(false)));
        responses.push(routes::unused_response());
        let server = Server::new(responses);
        let failure = client(&server)
            .with_retry(RetryPolicy::disabled())
            .unwrap()
            .knowledge_ingest_file_with_options(&path, configured_file())
            .unwrap_err();
        assert_failure(
            &failure,
            phase,
            phase != "upload",
            (phase == "wait").then_some("job"),
        );
        assert_eq!(
            failure.error.category(),
            ErrorCategory::Dependency,
            "{phase}: {:?}",
            failure.error
        );
        assert!(!failure.error.retryable());
        assert!(matches!(underlying(&failure.error), Error::Api(_)));
        assert_eq!(failure.metadata.unwrap().request_id, "final-attempt");
        for _ in 0..match phase {
            "upload" => 1,
            "submit" => 2,
            _ => 3,
        } {
            request(&server);
        }
        quiet(&server);
    }
}

#[test]
fn blocking_file_timeout_and_later_status_error_preserve_recovery_data() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    let server = Server::new(vec![
        response(201, upload("up", "ns"), ""),
        response(200, job("job", URI, "ns"), ""),
        response(200, status("job", "processing"), ECHO),
    ]);
    let failure = client(&server)
        .knowledge_ingest_file_with_options(&path, configured_file())
        .unwrap_err();
    assert_failure(&failure, "wait", true, Some("job"));
    assert!(matches!(underlying(&failure.error), Error::Timeout));
    assert_eq!(
        failure
            .error
            .ingest_context()
            .unwrap()
            .prepared_ingest
            .as_ref()
            .unwrap()
            .source_uri,
        URI
    );
    assert_status(
        failure
            .error
            .ingest_context()
            .unwrap()
            .last_status
            .as_deref()
            .unwrap(),
        &status("job", "processing"),
    );
    assert_eq!(failure.metadata.unwrap().attempts, 1);
    for _ in 0..3 {
        request(&server);
    }

    let server = Server::new(vec![
        response(200, status("job", "pending"), ""),
        response(200, "invalid json", ECHO),
    ]);
    let failure = client(&server)
        .knowledge_wait_for_ingest_with_options(
            "job",
            IngestWaitOptions::default().poll_interval(Duration::from_millis(5)),
        )
        .unwrap_err();
    assert_failure(&failure, "wait", false, Some("job"));
    assert_status(
        failure
            .error
            .ingest_context()
            .unwrap()
            .last_status
            .as_deref()
            .unwrap(),
        &status("job", "pending"),
    );
    assert!(matches!(underlying(&failure.error), Error::Protocol { .. }));
    assert_eq!(failure.metadata.unwrap().request_id, "final-attempt");
    for _ in 0..2 {
        request(&server);
    }
}

#[cfg(unix)]
#[test]
fn blocking_recovery_keeps_the_original_symlink_uri_and_every_submission_field() {
    use std::os::unix::fs::symlink;
    if run_in_subprocess(
        "knowledge_files::synchronous::blocking_recovery_keeps_the_original_symlink_uri_and_every_submission_field",
        "LOOM_BLOCKING_FILE_RECOVERY_CHILD",
    ) {
        return;
    }
    let dir = tempfile::tempdir().unwrap();
    let first = file(&dir, "first.pdf");
    let second = file(&dir, "second.pdf");
    let other_cwd = dir.path().join("other-cwd");
    std::fs::create_dir(&other_cwd).unwrap();
    let _restore_cwd = RestoreCwd::enter(dir.path());
    let link = Path::new("input.multi.pdf");
    symlink(&first, link).unwrap();
    let original_uri = raw_uri(link);
    let server = Server::new(vec![
        response(201, upload("up", "ns"), ""),
        refused(408, "REQUEST_TIMEOUT", Some(true)),
        response(200, job("recovered", &original_uri, "ns"), ""),
        response(200, status("recovered", "ready"), ""),
        routes::unused_response(),
    ]);
    let client = client(&server).with_retry(RetryPolicy::disabled()).unwrap();
    let failure = client
        .knowledge_start_file_ingest_with_options(link, configured_content())
        .unwrap_err();
    assert_failure(&failure, "submit", true, None);
    assert!(failure.error.retryable());
    let saved = failure
        .error
        .ingest_context()
        .unwrap()
        .prepared_ingest
        .as_deref()
        .unwrap();
    assert_eq!(saved.source_uri, original_uri);
    std::fs::remove_file(link).unwrap();
    symlink(&second, link).unwrap();
    std::fs::remove_file(&first).unwrap();
    assert_ne!(raw_uri(link), original_uri);
    std::env::set_current_dir(&other_cwd).unwrap();
    assert!(!link.exists());
    assert_eq!(
        client.knowledge_ingest(saved.clone()).unwrap().ingestion_id,
        "recovered"
    );
    assert_eq!(
        client.knowledge_wait_for_ingest("recovered").unwrap().state,
        "ready"
    );
    assert_upload_request(&request(&server), "ns", "input.multi.pdf", "");
    let original = request(&server);
    let recovery = request(&server);
    assert_configured(&original, &original_uri, "input.multi");
    assert_eq!(original.body, recovery.body);
    assert_identity(&recovery, "ns", "session");
    assert_ne!(
        original.headers["x-request-id"],
        recovery.headers["x-request-id"]
    );
    assert_status_request(&request(&server), "recovered", "ns");
    quiet(&server);
}

#[test]
fn blocking_lost_submission_is_not_replayed_despite_saved_request() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    let server = Server::new(vec![
        response(201, upload("up", "ns"), ""),
        "close".into(),
        routes::unused_response(),
    ]);
    let failure = client(&server)
        .knowledge_start_file_ingest_with_options(&path, configured_file())
        .unwrap_err();
    assert_failure(&failure, "submit", true, None);
    assert!(matches!(underlying(&failure.error), Error::Transport(_)));
    assert!(!failure.error.retryable());
    assert_eq!(failure.metadata.unwrap().status, None);
    request(&server);
    assert_configured(&request(&server), URI, "Title");
    quiet(&server);
}

#[test]
fn blocking_retry_override_reaches_the_async_worker_without_restarting_the_flow() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    let server = Server::new(vec![
        response(201, upload("up", "ns"), ""),
        refused(503, "AUTH_UNAVAILABLE", None),
        response(200, job("job", URI, "ns"), ""),
        routes::unused_response(),
    ]);
    let client = blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .retry(RetryPolicy::disabled())
        .build()
        .unwrap()
        .with_retry(retry_scope::immediate())
        .unwrap();
    let result = client
        .knowledge_start_file_ingest_with_options(&path, configured_file())
        .unwrap();
    assert_eq!(result.metadata.attempts, 2);
    assert_upload_request(&request(&server), "ns", "notes.pdf", "");
    let first = request(&server);
    let second = request(&server);
    assert_eq!(first.body, second.body);
    assert_eq!(
        first.headers["x-request-id"],
        second.headers["x-request-id"]
    );
    quiet(&server);

    let server = Server::new(vec![
        response(201, upload("up", "ns"), ""),
        refused(503, "AUTH_UNAVAILABLE", None),
        routes::unused_response(),
    ]);
    let client = blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .retry(retry_scope::immediate())
        .build()
        .unwrap()
        .with_retry(RetryPolicy::disabled())
        .unwrap();
    let failure = client
        .knowledge_start_file_ingest_with_options(&path, configured_file())
        .unwrap_err();
    assert_eq!(failure.metadata.unwrap().attempts, 1);
    request(&server);
    request(&server);
    quiet(&server);
}

#[test]
fn blocking_upload_paces_identical_bytes_and_download_keeps_server_errors() {
    let server = Server::new(vec![
        response(
            429,
            json!({"detail":{"code":"RATE_LIMITED","retry_after_s":0.01}}),
            "",
        ),
        response(201, upload("up", "ns"), ECHO),
        refused(404, "NOT_FOUND", Some(false)),
        refused(410, "BLOB_GONE", Some(false)),
        routes::unused_response(),
    ]);
    let client = client(&server);
    let result = client
        .knowledge_upload_with_options(
            BYTES.to_vec(),
            "notes.pdf",
            KnowledgeUploadOptions::default(),
        )
        .unwrap();
    assert_eq!(result.metadata.attempts, 2);
    let first = request(&server);
    let second = request(&server);
    assert_eq!(first.raw, second.raw);
    assert_eq!(first.line, second.line);
    assert_eq!(
        first.headers["x-request-id"],
        second.headers["x-request-id"]
    );
    for (status, code) in [(404, "NOT_FOUND"), (410, "BLOB_GONE")] {
        let failure = client
            .knowledge_download_with_options(URI, CallOptions::default())
            .unwrap_err();
        let Error::Api(api) = underlying(&failure.error) else {
            panic!("{failure:?}")
        };
        assert_eq!(api.status, status);
        assert_eq!(api.code, code);
        assert_eq!(failure.metadata.unwrap().attempts, 1);
        assert_download_request(&request(&server), "ns");
    }
    quiet(&server);
}

#[test]
fn blocking_download_rejects_redirects_with_response_metadata() {
    let server = Server::new(vec![response(307, "redirect body", ECHO)]);
    let failure = client(&server)
        .knowledge_download_with_options(URI, CallOptions::default().request_id("redirect"))
        .unwrap_err();
    let Error::Api(api) = &failure.error else {
        panic!("{failure:?}");
    };
    assert_eq!(api.status, 307);
    let metadata = failure.metadata.unwrap();
    assert_eq!(metadata.status, Some(307));
    assert_eq!(metadata.sent_request_id, "redirect");
    assert_eq!(metadata.request_id, "final-attempt");
    assert_eq!(metadata.attempts, 1);
    assert_download_request(&request(&server), "ns");
}

#[test]
fn blocking_file_upload_answers_a_redirect_with_the_fixed_error() {
    for status in [301, 302, 303, 307, 308] {
        // An upload that is followed or sent again is answered 201 and returns no error.
        let server = Server::respond_with(|url| {
            vec![
                response(
                    status,
                    upload("word-a", "ns"),
                    &format!("Location: {url}/elsewhere\r\n{ECHO}"),
                ),
                response(201, upload("up", "ns"), ""),
            ]
        });
        let failure = match client(&server).knowledge_upload_with_options(
            BYTES.to_vec(),
            "notes.pdf",
            KnowledgeUploadOptions::default(),
        ) {
            Err(failure) => failure,
            Ok(stored) => panic!("status {status}: {:?}", stored.data),
        };
        routes::assert_fixed_redirect_error(
            &failure.error,
            status,
            &["word-a", "elsewhere", "127.0.0.1"],
        );
        let sent = request(&server);
        assert_upload_request(&sent, "ns", "notes.pdf", "");
        let metadata = failure.metadata.unwrap();
        assert_eq!(metadata.status, Some(status));
        assert_eq!(metadata.sent_request_id, sent.headers["x-request-id"]);
        assert_eq!(metadata.request_id, "final-attempt");
        assert_eq!(metadata.attempts, 1);
        quiet(&server);
    }
}

#[tokio::test]
async fn blocking_file_methods_reject_calls_inside_a_tokio_runtime() {
    let server = Server::new(vec![routes::unused_response()]);
    let client = client(&server);
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    for failure in [
        client
            .knowledge_upload_with_options(
                BYTES.to_vec(),
                "notes.pdf",
                KnowledgeUploadOptions::default(),
            )
            .unwrap_err(),
        client
            .knowledge_download_with_options(URI, CallOptions::default())
            .unwrap_err(),
        client
            .knowledge_start_file_ingest_with_options(&path, FileIngestOptions::default())
            .unwrap_err(),
        client
            .knowledge_ingest_file_with_options(&path, FileIngestOptions::default())
            .unwrap_err(),
        client
            .knowledge_wait_for_ingest_with_options("job", IngestWaitOptions::default())
            .unwrap_err(),
    ] {
        assert!(matches!(failure.error, Error::Configuration(_)));
        assert!(failure.metadata.is_none());
    }
    no_request(&server).await;
}

#[test]
fn blocking_concurrent_files_keep_scope_uploads_and_job_ids_separate() {
    let dir = tempfile::tempdir().unwrap();
    let first_path = file(&dir, "one.pdf");
    let second_path = file(&dir, "two.pdf");
    let one = Server::new(vec![
        response(201, upload("up-one", "one"), ""),
        response(200, job("job-one", "repo://one", "one"), ""),
        response(200, status("job-one", "processing"), ""),
        response(200, status("job-one", "ready"), ""),
    ]);
    let two = Server::new(vec![
        response(201, upload("up-two", "two"), ""),
        response(200, job("job-two", "repo://two", "two"), ""),
        response(200, status("job-two", "processing"), ""),
        response(200, status("job-two", "ready"), ""),
    ]);
    let first = blocking::Client::builder("org", "one", "bot")
        .base_url(&one.url)
        .api_key("")
        .session_id("session-one")
        .build()
        .unwrap();
    let second = blocking::Client::builder("org", "two", "bot")
        .base_url(&two.url)
        .api_key("")
        .session_id("session-two")
        .build()
        .unwrap();
    let first = thread::spawn(move || {
        let job = first
            .knowledge_start_file_ingest_with_options(
                first_path,
                FileIngestOptions::default().source_uri("repo://one"),
            )
            .unwrap();
        first
            .knowledge_wait_for_ingest_with_options(
                &job.data.ingestion_id,
                IngestWaitOptions::default().poll_interval(Duration::from_millis(10)),
            )
            .unwrap()
            .data
    });
    let second = thread::spawn(move || {
        let job = second
            .knowledge_start_file_ingest_with_options(
                second_path,
                FileIngestOptions::default().source_uri("repo://two"),
            )
            .unwrap();
        second
            .knowledge_wait_for_ingest_with_options(
                &job.data.ingestion_id,
                IngestWaitOptions::default().poll_interval(Duration::from_millis(10)),
            )
            .unwrap()
            .data
    });
    assert_eq!(first.join().unwrap().ingestion_id, "job-one");
    assert_eq!(second.join().unwrap().ingestion_id, "job-two");
    let mut ids = std::collections::HashSet::new();
    for (server, namespace, session, upload_id, job_id, filename) in [
        (&one, "one", "session-one", "up-one", "job-one", "one.pdf"),
        (&two, "two", "session-two", "up-two", "job-two", "two.pdf"),
    ] {
        let uploaded = request(server);
        assert_upload_request(&uploaded, namespace, filename, "");
        assert!(ids.insert(uploaded.headers["x-request-id"].clone()));
        let submitted = request(server);
        assert_identity(&submitted, namespace, session);
        assert_eq!(submitted.body["upload_id"], upload_id);
        assert!(ids.insert(submitted.headers["x-request-id"].clone()));
        for _ in 0..2 {
            let polled = request(server);
            assert_status_request(&polled, job_id, namespace);
            assert!(ids.insert(polled.headers["x-request-id"].clone()));
        }
    }
}

#[test]
fn blocking_upload_missing_fields_are_protocol_errors_with_metadata() {
    let complete = upload("up", "ns");
    for key in complete.as_object().unwrap().keys() {
        let mut payload = complete.clone();
        payload.as_object_mut().unwrap().remove(key);
        let server = Server::new(vec![response(201, payload, ECHO)]);
        let failure = client(&server)
            .knowledge_upload_with_options(
                BYTES.to_vec(),
                "notes.pdf",
                KnowledgeUploadOptions::default(),
            )
            .unwrap_err();
        assert!(matches!(
            underlying(&failure.error),
            Error::Protocol { status: 201, .. }
        ));
        assert_eq!(failure.error.category(), ErrorCategory::Internal);
        assert!(!failure.error.retryable());
        assert_eq!(failure.metadata.unwrap().status, Some(201));
        request(&server);
    }
}

#[test]
fn blocking_upload_401_resends_only_changed_credentials_and_keeps_bytes_and_id() {
    for replacement in ["new-token", "old-token"] {
        let server = Server::new(vec![
            refused(401, "AUTH_INVALID", Some(false)),
            response(201, upload("up", "ns"), ""),
        ]);
        let refreshes = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let client = blocking::Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .credential_provider(Provider {
                replacement,
                refreshes: refreshes.clone(),
            })
            .build()
            .unwrap();
        let result = client.knowledge_upload_with_options(
            BYTES.to_vec(),
            "notes.pdf",
            KnowledgeUploadOptions::default(),
        );
        assert_eq!(refreshes.load(Ordering::SeqCst), 1);
        let first = request(&server);
        assert_eq!(first.headers["authorization"], "Bearer old-token");
        if replacement == "new-token" {
            assert_eq!(result.unwrap().metadata.attempts, 2);
            let second = request(&server);
            assert_eq!(second.headers["authorization"], "Bearer new-token");
            assert_eq!(first.raw, second.raw);
            assert_eq!(first.line, second.line);
            assert_eq!(
                first.headers["x-request-id"],
                second.headers["x-request-id"]
            );
        } else {
            assert_eq!(result.unwrap_err().metadata.unwrap().attempts, 1);
            quiet(&server);
        }
    }
}
