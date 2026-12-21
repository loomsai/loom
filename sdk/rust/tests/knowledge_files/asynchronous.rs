use super::*;

#[tokio::test]
async fn upload_default_and_options_keep_binary_contract_and_metadata() {
    let expected = upload("up", "ns");
    let server = Server::new(vec![
        response(201, &expected, ECHO),
        response(201, &expected, ECHO),
    ]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("writer-token")
        .session_id("session")
        .build()
        .unwrap();
    assert_upload(
        &client
            .knowledge_upload(BYTES.to_vec(), "notes #%.pdf")
            .await
            .unwrap(),
        &expected,
    );
    let result = client
        .knowledge_upload_with_options(
            BYTES.to_vec(),
            "notes #%.pdf",
            KnowledgeUploadOptions::default().content_type("application/pdf"),
        )
        .await
        .unwrap();
    assert_upload(&result.data, &expected);
    assert_eq!(result.metadata.status, Some(201));
    assert_eq!(result.metadata.request_id, "final-attempt");
    assert_eq!(result.metadata.schema_version.as_deref(), Some("schema-1"));
    assert_eq!(result.metadata.server_timing_ms, Some(12.5));
    assert_eq!(result.metadata.attempts, 1);
    let first = server.request().await;
    let second = server.request().await;
    assert_upload_request(&first, "ns", "notes #%.pdf", "");
    assert_upload_request(&second, "ns", "notes #%.pdf", "application/pdf");
    assert_eq!(first.headers["authorization"], "Bearer writer-token");
    assert_ne!(
        first.headers["x-request-id"],
        second.headers["x-request-id"]
    );
}

#[tokio::test]
async fn upload_missing_or_invalid_fields_are_protocol_errors() {
    let complete = upload("up", "ns");
    let mut payloads = vec!["not json".to_owned()];
    for key in complete.as_object().unwrap().keys() {
        let mut missing = complete.clone();
        missing.as_object_mut().unwrap().remove(key);
        payloads.push(missing.to_string());
        let mut wrong_type = complete.clone();
        wrong_type[key] = json!([]);
        payloads.push(wrong_type.to_string());
    }
    for payload in payloads {
        let server = Server::new(vec![response(201, payload, ECHO)]);
        let failure = server
            .client()
            .knowledge_upload_with_options(
                BYTES.to_vec(),
                "notes.pdf",
                KnowledgeUploadOptions::default(),
            )
            .await
            .unwrap_err();
        assert!(matches!(
            underlying(&failure.error),
            Error::Protocol { status: 201, .. }
        ));
        assert_eq!(failure.error.category(), ErrorCategory::Internal);
        assert!(!failure.error.retryable());
        assert_eq!(failure.metadata.unwrap().status, Some(201));
        server.request().await;
    }
}

#[tokio::test]
async fn file_routes_require_explicit_scope_before_any_request() {
    let server = Server::new(vec![routes::unused_response()]);
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    for (org, namespace) in [("", "ns"), ("org", ""), (" \t", "ns"), ("org", "\u{2003}")] {
        let client = Client::builder(org, namespace, "bot")
            .base_url(&server.url)
            .api_key("opaque-token")
            .build()
            .unwrap();
        let errors = [
            client
                .knowledge_upload(BYTES.to_vec(), "notes.pdf")
                .await
                .unwrap_err(),
            client.knowledge_download(URI).await.unwrap_err(),
            client.knowledge_start_file_ingest(&path).await.unwrap_err(),
            client.knowledge_ingest_file(&path).await.unwrap_err(),
        ];
        for error in errors {
            assert_eq!(error.category(), ErrorCategory::Input);
            assert!(matches!(underlying(&error), Error::Input(_)));
        }
    }
    no_request(&server).await;
}

#[tokio::test]
async fn download_default_and_options_return_bytes_without_local_fallback() {
    let server = Server::new(vec![
        response(
            200,
            "%PDF\0binary\r\n",
            "Content-Type: application/octet-stream\r\n",
        ),
        response(200, "# Text\n\nstored markdown\n", ECHO),
        refused(404, "NOT_FOUND", Some(false)),
        refused(410, "BLOB_GONE", Some(false)),
        routes::unused_response(),
    ]);
    let client = server.client();
    assert_eq!(
        client.knowledge_download(URI).await.unwrap(),
        b"%PDF\0binary\r\n"
    );
    let result = client
        .knowledge_download_with_options(
            URI,
            CallOptions::default()
                .request_id("download-1")
                .timeout(Duration::from_secs(2)),
        )
        .await
        .unwrap();
    assert_eq!(result.data, b"# Text\n\nstored markdown\n");
    assert_eq!(result.metadata.sent_request_id, "download-1");
    assert_eq!(result.metadata.request_id, "final-attempt");
    for (status, code) in [(404, "NOT_FOUND"), (410, "BLOB_GONE")] {
        let failure = client
            .knowledge_download_with_options(URI, CallOptions::default())
            .await
            .unwrap_err();
        let Error::Api(api) = underlying(&failure.error) else {
            panic!("{failure:?}")
        };
        assert_eq!(api.status, status);
        assert_eq!(api.code, code);
        assert_eq!(failure.metadata.unwrap().attempts, 1);
    }
    for _ in 0..4 {
        assert_download_request(&server.request().await, "ns");
    }
    no_request(&server).await;
}

#[tokio::test]
async fn download_rejects_retry_and_write_keys_before_dispatch() {
    let server = Server::new(vec![routes::unused_response()]);
    for options in [
        CallOptions::default().retry(RetryPolicy::disabled()),
        CallOptions::default().idempotency_key("not-supported"),
        CallOptions::default().timeout(Duration::ZERO),
        CallOptions::default().request_id("invalid\nid"),
    ] {
        let failure = server
            .client()
            .knowledge_download_with_options(URI, options)
            .await
            .unwrap_err();
        assert!(matches!(underlying(&failure.error), Error::Input(_)));
        assert!(failure.metadata.is_none());
    }
    no_request(&server).await;
}

#[tokio::test]
async fn download_rejects_redirects_with_response_metadata() {
    let server = Server::new(vec![response(307, "redirect body", ECHO)]);
    let failure = server
        .client()
        .knowledge_download_with_options(URI, CallOptions::default().request_id("redirect"))
        .await
        .unwrap_err();
    let Error::Api(api) = &failure.error else {
        panic!("{failure:?}");
    };
    assert_eq!(api.status, 307);
    let metadata = failure.metadata.unwrap();
    assert_eq!(metadata.sent_request_id, "redirect");
    assert_eq!(metadata.request_id, "final-attempt");
    assert_eq!(metadata.attempts, 1);
    assert_download_request(&server.request().await, "ns");
}

#[tokio::test]
async fn a_file_upload_answers_a_redirect_with_the_fixed_error() {
    // A complete upload answer, and nothing.
    let bodies = [upload("word-a", "ns").to_string(), String::new()];
    for status in [301, 302, 303, 307, 308] {
        for body in &bodies {
            // An upload that is followed or sent again is answered 201 and returns no error.
            let server = Server::respond_with(|url| {
                vec![
                    response(
                        status,
                        body,
                        &format!("Location: {url}/elsewhere\r\n{ECHO}"),
                    ),
                    response(201, upload("up", "ns"), ""),
                ]
            });
            let failure = match server
                .client()
                .knowledge_upload_with_options(
                    BYTES.to_vec(),
                    "notes.pdf",
                    KnowledgeUploadOptions::default(),
                )
                .await
            {
                Err(failure) => failure,
                Ok(stored) => panic!("status {status}, body {body:?}: {:?}", stored.data),
            };
            routes::assert_fixed_redirect_error(
                &failure.error,
                status,
                &["word-a", "elsewhere", "127.0.0.1"],
            );
            let request = server.request().await;
            assert_upload_request(&request, "ns", "notes.pdf", "");
            let metadata = failure.metadata.unwrap();
            assert_eq!(metadata.status, Some(status));
            assert_eq!(metadata.sent_request_id, request.headers["x-request-id"]);
            assert_eq!(metadata.request_id, "final-attempt");
            assert_eq!(metadata.attempts, 1);
            no_request(&server).await;
        }
    }
}

#[cfg(unix)]
#[tokio::test]
async fn failed_traversal_is_rejected_before_upload() {
    let dir = tempfile::tempdir().unwrap();
    let valid = file(&dir, "valid.pdf");
    let directory = dir.path().join("directory");
    std::fs::create_dir(&directory).unwrap();
    for path in [
        dir.path().join("missing/../valid.pdf"),
        valid.join("../valid.pdf"),
        dir.path().join("missing/../directory/../valid.pdf"),
    ] {
        assert!(std::fs::metadata(&path).is_err());
        let server = Server::new(vec![
            response(201, upload("up", "ns"), ""),
            response(200, job("job", &raw_uri(&valid), "ns"), ""),
        ]);
        let failure = server
            .client()
            .knowledge_start_file_ingest(&path)
            .await
            .unwrap_err();
        assert!(matches!(underlying(&failure), Error::FileIo(_)));
        assert!(failure.ingest_context().unwrap().upload.is_none());
        no_request(&server).await;
    }
    let server = Server::new(vec![
        response(201, upload("up", "ns"), ""),
        response(200, job("job", &raw_uri(&valid), "ns"), ""),
    ]);
    server
        .client()
        .knowledge_start_file_ingest(directory.join("../valid.pdf"))
        .await
        .unwrap();
    assert_upload_request(&server.request().await, "ns", "valid.pdf", "");
    server.request().await;
}

#[cfg(unix)]
#[tokio::test]
async fn retarget_during_read_keeps_bytes_and_uri_on_the_resolved_target() {
    if run_in_subprocess(
        "knowledge_files::asynchronous::retarget_during_read_keeps_bytes_and_uri_on_the_resolved_target",
        "LOOM_FIFO_RETARGET_CHILD",
    ) {
        return;
    }
    use std::{
        ffi::CString,
        io::Write,
        os::unix::{ffi::OsStrExt, fs::symlink},
    };
    let dir = subprocess::fifo_dir();
    let target = dir.path().join("first.fifo");
    let second = file(&dir, "second.pdf");
    let link = dir.path().join("input.multi.pdf");
    let native = CString::new(target.as_os_str().as_bytes()).unwrap();
    // The native string lives through mkfifo and belongs to this fixture.
    assert_eq!(unsafe { libc::mkfifo(native.as_ptr(), 0o600) }, 0);
    symlink(&target, &link).unwrap();
    let uri = raw_uri(&link);
    let server = Server::new(vec![
        response(201, upload("up", "ns"), ""),
        response(200, job("job", &uri, "ns"), ""),
    ]);
    let input = link.clone();
    let writer = tokio::task::spawn_blocking(move || {
        let mut output = std::fs::OpenOptions::new()
            .write(true)
            .open(&target)
            .unwrap();
        std::fs::remove_file(input.clone()).unwrap();
        symlink(second, input).unwrap();
        output.write_all(BYTES).unwrap();
    });
    subprocess::setup_failure();
    if subprocess::fault() == "absent-reader" {
        println!("FIFO reader absent");
        writer.await.unwrap();
        panic!("FIFO writer completed without a reader");
    }
    if subprocess::fault() == "early-error" {
        let failure = server
            .client()
            .knowledge_start_file_ingest_with_options(
                &link,
                FileIngestOptions::default().expected_revision(-1),
            )
            .await
            .unwrap_err();
        assert_failure(&failure, "prepare", false, None);
        assert!(matches!(underlying(&failure.error), Error::Input(_)));
        no_request(&server).await;
        println!("FIFO preparation rejected");
        panic!("FIFO preparation error before opening reader");
    }
    server
        .client()
        .knowledge_start_file_ingest(&link)
        .await
        .unwrap();
    writer.await.unwrap();
    assert_upload_request(&server.request().await, "ns", "input.multi.pdf", "");
    assert_defaults(&server.request().await, &uri, "input.multi");
}

#[tokio::test]
async fn all_file_methods_preserve_defaults_options_and_generated_identity() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.multi.pdf");
    let default_uri = raw_uri(&path);
    let server = Server::new(vec![
        response(201, upload("up", "server-returned-namespace"), ""),
        response(200, job("default-start", &default_uri, "ns"), ECHO),
        response(201, upload("up", "ns"), ""),
        response(200, job("options-start", URI, "ns"), ECHO),
        response(201, upload("up", "ns"), ""),
        response(200, job("default-wait", &default_uri, "ns"), ""),
        response(200, status("default-wait", "ready"), ECHO),
        response(201, upload("up", "ns"), ""),
        response(200, job("options-wait", URI, "ns"), ""),
        response(200, status("options-wait", "partial"), ECHO),
    ]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .session_id("session")
        .build()
        .unwrap();
    assert_eq!(
        client
            .knowledge_start_file_ingest(&path)
            .await
            .unwrap()
            .ingestion_id,
        "default-start"
    );
    let started = client
        .knowledge_start_file_ingest_with_options(&path, configured_file())
        .await
        .unwrap();
    assert_eq!(started.data.ingestion_id, "options-start");
    assert_eq!(started.metadata.request_id, "final-attempt");
    assert_eq!(started.metadata.attempts, 1);
    assert_status(
        &client.knowledge_ingest_file(&path).await.unwrap(),
        &status("default-wait", "ready"),
    );
    let finished = client
        .knowledge_ingest_file_with_options(&path, configured_file())
        .await
        .unwrap();
    assert_status(&finished.data, &status("options-wait", "partial"));
    assert_eq!(finished.metadata.request_id, "final-attempt");
    assert_eq!(finished.metadata.attempts, 1);
    let mut ids = std::collections::HashSet::new();
    for customized in [false, true, false, true] {
        let uploaded = server.request().await;
        assert_upload_request(&uploaded, "ns", "notes.multi.pdf", "");
        assert!(ids.insert(uploaded.headers["x-request-id"].clone()));
        let submitted = server.request().await;
        assert_identity(&submitted, "ns", "session");
        assert!(ids.insert(submitted.headers["x-request-id"].clone()));
        if customized {
            assert_configured(&submitted, URI, "Title");
        } else {
            assert_defaults(&submitted, &default_uri, "notes.multi");
        }
        if ids.len() >= 6 {
            let polled = server.request().await;
            assert_status_request(
                &polled,
                if customized {
                    "options-wait"
                } else {
                    "default-wait"
                },
                "ns",
            );
            assert!(ids.insert(polled.headers["x-request-id"].clone()));
        }
    }
}

#[tokio::test]
async fn an_older_servers_ignored_fields_reach_the_submission_metadata() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    let mut submitted = job("job", URI, "ns");
    submitted["ignored_args"] = json!(["source_link", "source_modified_at"]);
    let server = Server::new(vec![
        response(201, upload("up", "ns"), ""),
        response(200, submitted, ECHO),
    ]);
    let started = server
        .client()
        .knowledge_start_file_ingest_with_options(&path, configured_file())
        .await
        .unwrap();
    assert_eq!(started.data.ingestion_id, "job");
    assert_eq!(
        started.metadata.ignored_args,
        ["source_link", "source_modified_at"]
    );
    assert!(started.metadata.degraded.is_empty());
    server.request().await;
    assert_configured(&server.request().await, URI, "Title");
}

#[tokio::test]
async fn raw_path_defaults_keep_special_characters_dotfiles_and_input_stem() {
    let dir = tempfile::tempdir().unwrap();
    for name in [
        "notes #%.pdf",
        "notes.\u{4e2d}\u{6587}.pdf",
        ".notes",
        "notes.multi.pdf",
    ] {
        let path = file(&dir, name);
        let uri = raw_uri(&path);
        let server = Server::new(vec![
            response(201, upload("up", "ns"), ""),
            response(200, job("job", &uri, "ns"), ""),
        ]);
        server
            .client()
            .knowledge_start_file_ingest_with_options(
                &path,
                FileIngestOptions::default().source_uri("").title(""),
            )
            .await
            .unwrap();
        assert_upload_request(&server.request().await, "ns", name, "");
        let request = server.request().await;
        assert_eq!(request.body["source_uri"], uri);
        assert_eq!(request.body["title"], "");
    }
}

#[tokio::test]
async fn revision_validation_handles_arbitrary_precision_without_narrowing() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    let server = Server::new(vec![routes::unused_response()]);
    for number in ["-1", "-184467440737095516160000000000000000000"] {
        let integer: Integer = serde_json::from_str(number).unwrap();
        let failure = server
            .client()
            .knowledge_start_file_ingest_with_options(
                &path,
                FileIngestOptions::default().expected_revision(integer),
            )
            .await
            .unwrap_err();
        assert!(matches!(underlying(&failure.error), Error::Input(_)));
        assert!(failure.metadata.is_none());
    }
    no_request(&server).await;
    for number in ["0", "6", "184467440737095516160000000000000000000"] {
        let integer: Integer = serde_json::from_str(number).unwrap();
        let server = Server::new(vec![
            response(201, upload("up", "ns"), ""),
            response(200, job("job", URI, "ns"), ""),
        ]);
        server
            .client()
            .knowledge_start_file_ingest_with_options(
                &path,
                FileIngestOptions::default()
                    .source_uri(URI)
                    .expected_revision(integer),
            )
            .await
            .unwrap();
        server.request().await;
        assert_eq!(
            server.request().await.body["expected_revision"].to_string(),
            number
        );
    }
}

#[tokio::test]
async fn wait_returns_every_terminal_and_not_found_status_without_rewriting() {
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
        assert_status(
            &server
                .client()
                .knowledge_wait_for_ingest("job")
                .await
                .unwrap(),
            &expected,
        );
        assert_status_request(&server.request().await, "job", "ns");
        no_request(&server).await;
    }
}

#[tokio::test]
async fn wait_polls_running_states_and_uses_only_final_attempt_metadata() {
    let server = Server::new(vec![
        response(200, status("job", "pending"), "X-Request-Id: pending\r\n"),
        response(
            200,
            status("job", "processing"),
            "X-Request-Id: processing\r\n",
        ),
        response(200, status("job", "ready"), ECHO),
    ]);
    let result = server
        .client()
        .knowledge_wait_for_ingest_with_options(
            "job",
            IngestWaitOptions::default().poll_interval(Duration::from_millis(10)),
        )
        .await
        .unwrap();
    assert_status(&result.data, &status("job", "ready"));
    assert_eq!(result.metadata.request_id, "final-attempt");
    assert_eq!(result.metadata.attempts, 1);
    let mut ids = std::collections::HashSet::new();
    for _ in 0..3 {
        let request = server.request().await;
        assert_status_request(&request, "job", "ns");
        assert!(ids.insert(request.headers["x-request-id"].clone()));
    }
}

#[tokio::test]
async fn zero_timeout_queries_first_and_unknown_states_keep_timeout_context() {
    for state in ["ready", "processing", "future-state"] {
        let server = Server::new(vec![
            response(200, status("job", state), ECHO),
            routes::unused_response(),
        ]);
        let result = server
            .client()
            .knowledge_wait_for_ingest_with_options(
                "job",
                IngestWaitOptions::default().timeout(Duration::ZERO),
            )
            .await;
        if state == "ready" {
            assert_status(&result.unwrap().data, &status("job", state));
        } else {
            let failure = result.unwrap_err();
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
        }
        server.request().await;
        no_request(&server).await;
    }
}

#[tokio::test]
async fn zero_poll_is_rejected_and_large_timeout_does_not_overflow() {
    let server = Server::new(vec![response(200, status("job", "ready"), "")]);
    let failure = server
        .client()
        .knowledge_wait_for_ingest_with_options(
            "job",
            IngestWaitOptions::default().poll_interval(Duration::ZERO),
        )
        .await
        .unwrap_err();
    assert!(matches!(underlying(&failure.error), Error::Input(_)));
    assert!(failure.metadata.is_none());
    assert!(failure
        .error
        .ingest_context()
        .unwrap()
        .last_status
        .is_none());
    no_request(&server).await;
    assert_eq!(
        server
            .client()
            .knowledge_wait_for_ingest_with_options(
                "job",
                IngestWaitOptions::default().timeout(Duration::MAX),
            )
            .await
            .unwrap()
            .data
            .state,
        "ready"
    );
    server.request().await;
}

#[tokio::test]
async fn wait_sleeps_the_full_interval_and_does_not_interrupt_slow_terminal_requests() {
    let server = Server::new(vec![
        response(200, status("job", "processing"), ""),
        response(200, status("job", "processing"), ECHO),
    ]);
    let client = server.client();
    let waiting = client.knowledge_wait_for_ingest_with_options(
        "job",
        IngestWaitOptions::default()
            .timeout(Duration::from_millis(100))
            .poll_interval(Duration::from_millis(200)),
    );
    tokio::pin!(waiting);
    tokio::select! {
        request = server.request() => assert_status_request(&request, "job", "ns"),
        result = &mut waiting => panic!("finished before first request: {result:?}"),
    }
    let first = Instant::now();
    let failure = waiting.await.unwrap_err();
    assert!(first.elapsed() >= Duration::from_millis(190));
    assert!(matches!(underlying(&failure.error), Error::Timeout));
    server.request().await;

    let server = Server::new(vec![format!(
        "delayed:{}",
        response(200, status("job", "ready"), "")
    )]);
    let started = Instant::now();
    let result = server
        .client()
        .knowledge_wait_for_ingest_with_options(
            "job",
            IngestWaitOptions::default().timeout(Duration::from_millis(10)),
        )
        .await
        .unwrap();
    assert_eq!(result.data.state, "ready");
    assert!(started.elapsed() >= Duration::from_millis(200));
    server.request().await;
}

#[tokio::test]
async fn http_timeout_is_not_the_file_wait_timeout() {
    let server = Server::new(vec!["hold-body".into()]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .timeout(Duration::from_millis(30))
        .retry(RetryPolicy::disabled())
        .build()
        .unwrap();
    let failure = client
        .knowledge_wait_for_ingest_with_options(
            "job",
            IngestWaitOptions::default().timeout(Duration::from_secs(60)),
        )
        .await
        .unwrap_err();
    assert_failure(&failure, "wait", false, Some("job"));
    assert!(matches!(underlying(&failure.error), Error::Transport(e) if e.is_timeout()));
    assert_eq!(failure.metadata.unwrap().status, Some(200));
    assert!(failure
        .error
        .ingest_context()
        .unwrap()
        .last_status
        .is_none());
    server.request().await;
}

#[tokio::test]
async fn read_and_upload_failures_do_not_submit() {
    let dir = tempfile::tempdir().unwrap();
    let server = Server::new(vec![routes::unused_response()]);
    let failure = server
        .client()
        .knowledge_start_file_ingest_with_options(
            dir.path().join("absent.pdf"),
            FileIngestOptions::default(),
        )
        .await
        .unwrap_err();
    let context = failure.error.ingest_context().unwrap();
    assert_eq!(context.phase, "prepare");
    assert!(context.upload.is_none());
    assert!(context.prepared_ingest.is_none());
    assert_eq!(failure.error.category(), ErrorCategory::Dependency);
    assert!(!failure.error.retryable());
    assert!(underlying(&failure.error)
        .source()
        .unwrap()
        .is::<std::io::Error>());
    assert!(failure.metadata.is_none());
    no_request(&server).await;
    let path = file(&dir, "notes.pdf");
    let server = Server::new(vec![
        refused(503, "OVERLOADED", None),
        routes::unused_response(),
    ]);
    let failure = server
        .client()
        .knowledge_ingest_file_with_options(&path, configured_file())
        .await
        .unwrap_err();
    assert_failure(&failure, "upload", false, None);
    assert!(!failure.error.retryable());
    assert_eq!(failure.metadata.unwrap().attempts, 1);
    assert_upload_request(&server.request().await, "ns", "notes.pdf", "");
    no_request(&server).await;
}

#[tokio::test]
async fn submit_and_status_failures_preserve_complete_context_and_original_error() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    for phase in ["submit", "wait"] {
        let mut responses = vec![response(201, upload("up", "ns"), "")];
        if phase == "wait" {
            responses.push(response(200, job("job", URI, "ns"), ""));
        }
        responses.push(refused(403, "AUTH_INSUFFICIENT", Some(false)));
        responses.push(routes::unused_response());
        let server = Server::new(responses);
        let failure = server
            .client()
            .knowledge_ingest_file_with_options(&path, configured_file())
            .await
            .unwrap_err();
        assert_failure(&failure, phase, true, (phase == "wait").then_some("job"));
        let context = failure.error.ingest_context().unwrap();
        assert_eq!(context.upload.as_ref().unwrap().upload_id, "up");
        let saved = serde_json::to_value(context.prepared_ingest.as_ref().unwrap()).unwrap();
        assert_eq!(saved["source_uri"], URI);
        assert_eq!(saved["title"], "Title");
        assert_eq!(saved["metadata"]["private_marker"], "do-not-display");
        assert!(context.last_status.is_none());
        let Error::Api(api) = underlying(&failure.error) else {
            panic!("{failure:?}")
        };
        assert_eq!(api.code, "AUTH_INSUFFICIENT");
        assert!(underlying(&failure.error)
            .source()
            .unwrap()
            .is::<clickhouse_loom::ApiError>());
        let metadata = failure.metadata.unwrap();
        assert_eq!(metadata.request_id, "final-attempt");
        assert_eq!(metadata.status, Some(403));
        assert_eq!(metadata.attempts, 1);
        for _ in 0..if phase == "wait" { 3 } else { 2 } {
            server.request().await;
        }
        no_request(&server).await;
    }
}

#[tokio::test]
async fn later_status_error_and_file_timeout_retain_last_status_and_prepared_request() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    let server = Server::new(vec![
        response(200, status("job", "processing"), ""),
        response(200, "not json", ECHO),
    ]);
    let failure = server
        .client()
        .knowledge_wait_for_ingest_with_options(
            "job",
            IngestWaitOptions::default().poll_interval(Duration::from_millis(5)),
        )
        .await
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
        &status("job", "processing"),
    );
    assert!(matches!(underlying(&failure.error), Error::Protocol { .. }));
    assert_eq!(failure.metadata.unwrap().request_id, "final-attempt");
    server.request().await;
    server.request().await;

    let server = Server::new(vec![
        response(201, upload("up", "ns"), ""),
        response(200, job("job", URI, "ns"), ""),
        response(200, status("job", "processing"), ECHO),
    ]);
    let failure = server
        .client()
        .knowledge_ingest_file_with_options(&path, configured_file())
        .await
        .unwrap_err();
    assert_failure(&failure, "wait", true, Some("job"));
    assert!(matches!(underlying(&failure.error), Error::Timeout));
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
        server.request().await;
    }
}

#[cfg(unix)]
#[tokio::test]
async fn recovery_clones_actual_submission_after_symlink_changes_without_reuploading() {
    use std::os::unix::fs::symlink;
    if run_in_subprocess(
        "knowledge_files::asynchronous::recovery_clones_actual_submission_after_symlink_changes_without_reuploading",
        "LOOM_ASYNC_FILE_RECOVERY_CHILD",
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
        response(200, job("recovered", &original_uri, "ns"), ECHO),
        response(200, status("recovered", "ready"), ""),
        routes::unused_response(),
    ]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("writer-token")
        .session_id("session")
        .retry(RetryPolicy::disabled())
        .build()
        .unwrap();
    let failure = client
        .knowledge_start_file_ingest_with_options(link, configured_content())
        .await
        .unwrap_err();
    assert_failure(&failure, "submit", true, None);
    assert!(failure.error.retryable());
    assert_eq!(failure.metadata.as_ref().unwrap().attempts, 1);
    let saved: &KnowledgeIngestInput = failure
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
    let recovered = client.knowledge_ingest(saved.clone()).await.unwrap();
    assert_eq!(recovered.ingestion_id, "recovered");
    assert_eq!(
        client
            .knowledge_wait_for_ingest("recovered")
            .await
            .unwrap()
            .state,
        "ready"
    );
    assert_upload_request(&server.request().await, "ns", "input.multi.pdf", "");
    let original = server.request().await;
    let recovery = server.request().await;
    assert_configured(&original, &original_uri, "input.multi");
    assert_eq!(recovery.body, original.body);
    assert_identity(&recovery, "ns", "session");
    assert_ne!(
        original.headers["x-request-id"],
        recovery.headers["x-request-id"]
    );
    assert_status_request(&server.request().await, "recovered", "ns");
    no_request(&server).await;
}

#[tokio::test]
async fn lost_submission_response_keeps_request_but_does_not_authorize_automatic_resubmit() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    let server = Server::new(vec![
        response(201, upload("up", "ns"), ""),
        "close".into(),
        routes::unused_response(),
    ]);
    let failure = server
        .client()
        .knowledge_start_file_ingest_with_options(&path, configured_file())
        .await
        .unwrap_err();
    assert_failure(&failure, "submit", true, None);
    assert!(matches!(underlying(&failure.error), Error::Transport(_)));
    assert!(!failure.error.retryable());
    assert_eq!(failure.metadata.unwrap().status, None);
    server.request().await;
    assert_configured(&server.request().await, URI, "Title");
    no_request(&server).await;
}

#[tokio::test]
async fn upload_pacing_keeps_bytes_query_and_id_and_honors_budget() {
    let paced = response(
        429,
        json!({"detail":{"code":"RATE_LIMITED","retry_after_s":0.01}}),
        "",
    );
    let server = Server::new(vec![paced, response(201, upload("up", "ns"), ECHO)]);
    let result = server
        .client()
        .knowledge_upload_with_options(
            BYTES.to_vec(),
            "notes.pdf",
            KnowledgeUploadOptions::default(),
        )
        .await
        .unwrap();
    assert_eq!(result.metadata.attempts, 2);
    let first = server.request().await;
    let second = server.request().await;
    assert_upload_request(&first, "ns", "notes.pdf", "");
    assert_eq!(first.raw, second.raw);
    assert_eq!(first.line, second.line);
    assert_eq!(
        first.headers["x-request-id"],
        second.headers["x-request-id"]
    );
    let server = Server::new(vec![
        response(
            429,
            json!({"detail":{"code":"RATE_LIMITED"}}),
            "Retry-After: 3600\r\n",
        ),
        routes::unused_response(),
    ]);
    let failure = server
        .client()
        .knowledge_upload_with_options(
            BYTES.to_vec(),
            "notes.pdf",
            KnowledgeUploadOptions::default(),
        )
        .await
        .unwrap_err();
    assert_eq!(failure.metadata.unwrap().attempts, 1);
    server.request().await;
    no_request(&server).await;
}

#[tokio::test]
async fn upload_401_replacement_resends_only_when_credentials_change() {
    for replacement in ["new-token", "old-token"] {
        let server = Server::new(vec![
            refused(401, "AUTH_INVALID", Some(false)),
            response(201, upload("up", "ns"), ""),
        ]);
        let refreshes = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let client = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .credential_provider(Provider {
                replacement,
                refreshes: refreshes.clone(),
            })
            .build()
            .unwrap();
        let result = client
            .knowledge_upload_with_options(
                BYTES.to_vec(),
                "notes.pdf",
                KnowledgeUploadOptions::default(),
            )
            .await;
        assert_eq!(refreshes.load(Ordering::SeqCst), 1);
        let first = server.request().await;
        assert_eq!(first.headers["authorization"], "Bearer old-token");
        if replacement == "new-token" {
            assert_eq!(result.unwrap().metadata.attempts, 2);
            let second = server.request().await;
            assert_eq!(second.headers["authorization"], "Bearer new-token");
            assert_eq!(first.raw, second.raw);
            assert_eq!(first.line, second.line);
            assert_eq!(
                first.headers["x-request-id"],
                second.headers["x-request-id"]
            );
        } else {
            assert_eq!(result.unwrap_err().metadata.unwrap().attempts, 1);
            no_request(&server).await;
        }
    }
}

#[tokio::test]
async fn generated_submit_retries_only_when_handler_did_not_run() {
    let dir = tempfile::tempdir().unwrap();
    let path = file(&dir, "notes.pdf");
    for (code, retry) in [("AUTH_UNAVAILABLE", true), ("OVERLOADED", false)] {
        let server = Server::new(vec![
            response(201, upload("up", "ns"), ""),
            refused(503, code, None),
            response(200, job("job", URI, "ns"), ""),
        ]);
        let client = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("")
            .retry(retry_scope::immediate())
            .build()
            .unwrap();
        let result = client
            .knowledge_start_file_ingest_with_options(&path, configured_file())
            .await;
        assert_eq!(result.is_ok(), retry, "{code}");
        server.request().await;
        let first = server.request().await;
        if retry {
            assert_eq!(result.unwrap().metadata.attempts, 2);
            let second = server.request().await;
            assert_eq!(first.body, second.body);
            assert_eq!(
                first.headers["x-request-id"],
                second.headers["x-request-id"]
            );
            assert!(!second.headers.contains_key("idempotency-key"));
        } else {
            assert!(!result.unwrap_err().error.retryable());
            no_request(&server).await;
        }
    }
}

#[tokio::test]
async fn status_pacing_can_exceed_wait_timeout_before_status_is_examined() {
    let server = Server::new(vec![
        response(
            429,
            json!({"detail":{"code":"RATE_LIMITED","retry_after_s":0.05}}),
            "",
        ),
        response(200, status("job", "processing"), ECHO),
    ]);
    let failure = server
        .client()
        .knowledge_wait_for_ingest_with_options(
            "job",
            IngestWaitOptions::default().timeout(Duration::from_millis(1)),
        )
        .await
        .unwrap_err();
    assert!(matches!(underlying(&failure.error), Error::Timeout));
    assert_eq!(failure.metadata.unwrap().attempts, 2);
    let first = server.request().await;
    let second = server.request().await;
    assert_eq!(
        first.headers["x-request-id"],
        second.headers["x-request-id"]
    );
}

#[tokio::test]
async fn dropping_wait_does_not_cancel_the_job_and_explicit_cancel_remains_available() {
    let server = Server::new(vec![
        response(200, status("job", "processing"), ""),
        response(
            200,
            json!({"found":true,"state":"processing","cancelled":true}),
            "",
        ),
        routes::unused_response(),
    ]);
    let client = server.client();
    {
        let waiting = client.knowledge_wait_for_ingest("job");
        tokio::pin!(waiting);
        tokio::select! {
            request = server.request() => assert_status_request(&request, "job", "ns"),
            result = &mut waiting => panic!("unexpected finish: {result:?}"),
        }
    }
    no_request(&server).await;
    let cancelled = client
        .knowledge_ingest_cancel(clickhouse_loom::KnowledgeIngestCancelInput::new("job"))
        .await
        .unwrap();
    assert!(cancelled.cancelled);
    let request = server.request().await;
    assert_eq!(request.line, "POST /v1/knowledge.ingest_cancel HTTP/1.1");
    assert_eq!(request.body["ingestion_id"], "job");
    no_request(&server).await;
}

#[tokio::test]
async fn concurrent_uploads_keep_scope_hash_and_request_id_separate() {
    let server = Server::new(vec!["pair".into(), response(201, upload("up", "ns"), "")]);
    let first = Client::builder("org", "one", "bot")
        .base_url(&server.url)
        .api_key("")
        .build()
        .unwrap();
    let second = Client::builder("org", "two", "bot")
        .base_url(&server.url)
        .api_key("")
        .build()
        .unwrap();
    let (a, b) = tokio::join!(
        first.knowledge_upload(BYTES.to_vec(), "one.pdf"),
        second.knowledge_upload(b"other bytes".to_vec(), "two.pdf"),
    );
    a.unwrap();
    b.unwrap();
    let a = server.request().await;
    let b = server.request().await;
    assert_ne!(a.headers["x-request-id"], b.headers["x-request-id"]);
    let requests = [a, b];
    for (namespace, filename, bytes) in [
        ("one", "one.pdf", BYTES),
        ("two", "two.pdf", b"other bytes".as_slice()),
    ] {
        let request = requests
            .iter()
            .find(|r| query(r).1["namespace"] == namespace)
            .unwrap();
        assert_eq!(request.raw, bytes);
        assert_eq!(query(request).1["filename"], filename);
        assert_eq!(query(request).1["sha256"], digest(bytes));
    }
}

#[cfg(unix)]
#[tokio::test]
async fn explicit_uri_does_not_bypass_non_utf8_full_path_validation() {
    use std::os::unix::ffi::OsStringExt;
    let dir = tempfile::tempdir().unwrap();
    let parent = dir
        .path()
        .join(std::ffi::OsString::from_vec(b"bad-\xff".to_vec()));
    let path = parent.join("valid.pdf");
    // Validation precedes I/O, including on filesystems that reject such names.
    let server = Server::new(vec![routes::unused_response()]);
    let failure = server
        .client()
        .knowledge_start_file_ingest_with_options(
            &path,
            FileIngestOptions::default().source_uri(URI),
        )
        .await
        .unwrap_err();
    assert!(matches!(underlying(&failure.error), Error::Input(_)));
    assert!(failure.metadata.is_none());
    no_request(&server).await;
}

#[tokio::test]
async fn concurrent_file_submission_and_wait_keep_scope_bytes_and_job_ids_separate() {
    let dir = tempfile::tempdir().unwrap();
    let first_path = file(&dir, "one.pdf");
    let second_path = file(&dir, "two.pdf");
    let other_bytes = b"second file\0";
    std::fs::write(&second_path, other_bytes).unwrap();
    let one = Server::new(vec![
        response(201, upload("up-one", "one"), ""),
        response(200, job("job-one", "repo://one", "one"), ""),
        response(200, status("job-one", "processing"), ""),
        response(200, status("job-one", "ready"), ""),
    ]);
    let mut second_upload = upload("up-two", "two");
    second_upload["sha256"] = json!(digest(other_bytes));
    second_upload["size"] = json!(other_bytes.len());
    let two = Server::new(vec![
        response(201, second_upload, ""),
        response(200, job("job-two", "repo://two", "two"), ""),
        response(200, status("job-two", "processing"), ""),
        response(200, status("job-two", "ready"), ""),
    ]);
    let first = Client::builder("org", "one", "bot")
        .base_url(&one.url)
        .api_key("")
        .session_id("session-one")
        .build()
        .unwrap();
    let second = Client::builder("org", "two", "bot")
        .base_url(&two.url)
        .api_key("")
        .session_id("session-two")
        .build()
        .unwrap();
    let (a, b) = tokio::join!(
        async {
            let job = first
                .knowledge_start_file_ingest_with_options(
                    &first_path,
                    FileIngestOptions::default().source_uri("repo://one"),
                )
                .await
                .unwrap();
            first
                .knowledge_wait_for_ingest_with_options(
                    &job.data.ingestion_id,
                    IngestWaitOptions::default().poll_interval(Duration::from_millis(10)),
                )
                .await
                .unwrap()
        },
        async {
            let job = second
                .knowledge_start_file_ingest_with_options(
                    &second_path,
                    FileIngestOptions::default().source_uri("repo://two"),
                )
                .await
                .unwrap();
            second
                .knowledge_wait_for_ingest_with_options(
                    &job.data.ingestion_id,
                    IngestWaitOptions::default().poll_interval(Duration::from_millis(10)),
                )
                .await
                .unwrap()
        }
    );
    assert_eq!(a.data.ingestion_id, "job-one");
    assert_eq!(b.data.ingestion_id, "job-two");
    let mut ids = std::collections::HashSet::new();
    for (server, namespace, session, upload_id, job_id, bytes) in [
        (&one, "one", "session-one", "up-one", "job-one", BYTES),
        (
            &two,
            "two",
            "session-two",
            "up-two",
            "job-two",
            other_bytes.as_slice(),
        ),
    ] {
        let uploaded = server.request().await;
        assert_eq!(query(&uploaded).1["namespace"], namespace);
        assert_eq!(query(&uploaded).1["sha256"], digest(bytes));
        assert_eq!(uploaded.raw, bytes);
        assert!(ids.insert(uploaded.headers["x-request-id"].clone()));
        let submitted = server.request().await;
        assert_identity(&submitted, namespace, session);
        assert_eq!(submitted.body["upload_id"], upload_id);
        assert!(ids.insert(submitted.headers["x-request-id"].clone()));
        for _ in 0..2 {
            let polled = server.request().await;
            assert_status_request(&polled, job_id, namespace);
            assert!(ids.insert(polled.headers["x-request-id"].clone()));
        }
    }
}

#[tokio::test]
async fn upload_transport_loss_never_replays_the_route() {
    let server = Server::new(vec!["close".into(), routes::unused_response()]);
    let failure = server
        .client()
        .knowledge_upload_with_options(
            BYTES.to_vec(),
            "notes.pdf",
            KnowledgeUploadOptions::default(),
        )
        .await
        .unwrap_err();
    assert!(matches!(underlying(&failure.error), Error::Transport(_)));
    assert!(!failure.error.retryable());
    assert_eq!(failure.metadata.unwrap().attempts, 1);
    assert_upload_request(&server.request().await, "ns", "notes.pdf", "");
    no_request(&server).await;
}

#[tokio::test]
async fn download_401_replacement_keeps_query_and_logical_request_id() {
    let server = Server::new(vec![
        refused(401, "AUTH_INVALID", Some(false)),
        response(200, "download\0bytes", ""),
    ]);
    let refreshes = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(Provider {
            replacement: "new-token",
            refreshes: refreshes.clone(),
        })
        .build()
        .unwrap();
    let result = client
        .knowledge_download_with_options(URI, CallOptions::default().request_id("download-renew"))
        .await
        .unwrap();
    assert_eq!(result.data, b"download\0bytes");
    assert_eq!(result.metadata.attempts, 2);
    assert_eq!(refreshes.load(Ordering::SeqCst), 1);
    let first = server.request().await;
    let second = server.request().await;
    assert_download_request(&first, "ns");
    assert_eq!(first.line, second.line);
    assert_eq!(
        first.headers["x-request-id"],
        second.headers["x-request-id"]
    );
    assert_eq!(second.headers["authorization"], "Bearer new-token");
}

#[cfg(unix)]
struct FifoWriter {
    cancelled: Arc<std::sync::atomic::AtomicBool>,
    worker: Option<thread::JoinHandle<bool>>,
}

#[cfg(unix)]
impl FifoWriter {
    fn join(mut self) -> bool {
        self.worker.take().unwrap().join().unwrap()
    }

    fn cancel_and_join(self) -> bool {
        self.cancelled.store(true, Ordering::SeqCst);
        self.join()
    }
}

#[cfg(unix)]
impl Drop for FifoWriter {
    fn drop(&mut self) {
        self.cancelled.store(true, Ordering::SeqCst);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}

#[cfg(unix)]
fn fifo_writer(path: std::path::PathBuf, receiver: std::sync::mpsc::Receiver<()>) -> FifoWriter {
    use std::os::unix::fs::OpenOptionsExt;
    let cancelled = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let cancel = cancelled.clone();
    let worker = thread::spawn(move || {
        // Pair with the reader independently of the heartbeat, but allow cancellation.
        let mut output = loop {
            if cancel.load(Ordering::SeqCst) {
                return false;
            }
            match std::fs::OpenOptions::new()
                .write(true)
                .custom_flags(libc::O_NONBLOCK)
                .open(&path)
            {
                Ok(output) => break output,
                Err(error) if error.raw_os_error() == Some(libc::ENXIO) => {
                    thread::sleep(Duration::from_millis(5));
                }
                Err(error) => panic!("FIFO writer open: {error}"),
            }
        };
        // A missed heartbeat still releases the reader, including a late open.
        let heartbeat = receiver.recv_timeout(Duration::from_millis(500)).is_ok();
        output.write_all(BYTES).unwrap();
        heartbeat
    });
    FifoWriter {
        cancelled,
        worker: Some(worker),
    }
}

#[cfg(unix)]
#[test]
fn fifo_writer_cancels_and_joins_without_a_reader() {
    if run_in_subprocess(
        "knowledge_files::asynchronous::fifo_writer_cancels_and_joins_without_a_reader",
        "LOOM_FIFO_CANCEL_CHILD",
    ) {
        return;
    }
    use std::os::unix::ffi::OsStrExt;
    for disconnected in [false, true] {
        let dir = subprocess::fifo_dir();
        let path = dir.path().join("unread.pdf");
        let cpath = std::ffi::CString::new(path.as_os_str().as_bytes()).unwrap();
        // SAFETY: cpath belongs to this fixture and is live through mkfifo.
        assert_eq!(unsafe { libc::mkfifo(cpath.as_ptr(), 0o600) }, 0);
        let (sender, receiver) = std::sync::mpsc::channel();
        let writer = fifo_writer(path, receiver);
        if disconnected {
            drop(sender);
        }
        assert!(!writer.cancel_and_join());
    }
}

#[cfg(unix)]
#[test]
fn fifo_cleanup_releases_a_late_reader_without_a_heartbeat() {
    if run_in_subprocess(
        "knowledge_files::asynchronous::fifo_cleanup_releases_a_late_reader_without_a_heartbeat",
        "LOOM_FIFO_LATE_CHILD",
    ) {
        return;
    }
    use std::os::unix::ffi::OsStrExt;
    for disconnected in [false, true] {
        let dir = subprocess::fifo_dir();
        let path = dir.path().join("late.pdf");
        let cpath = std::ffi::CString::new(path.as_os_str().as_bytes()).unwrap();
        // SAFETY: cpath is a live NUL-terminated path owned by this fixture.
        assert_eq!(unsafe { libc::mkfifo(cpath.as_ptr(), 0o600) }, 0);
        let (sender, receiver) = std::sync::mpsc::channel();
        let writer = fifo_writer(path.clone(), receiver);
        if disconnected {
            drop(sender);
        }
        std::thread::sleep(Duration::from_millis(600));
        assert_eq!(std::fs::read(path).unwrap(), BYTES);
        assert!(!writer.join());
    }
}

#[cfg(unix)]
#[test]
fn reading_a_file_does_not_block_the_async_executor() {
    if run_in_subprocess(
        "knowledge_files::asynchronous::reading_a_file_does_not_block_the_async_executor",
        "LOOM_FIFO_EXECUTOR_CHILD",
    ) {
        return;
    }
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .max_blocking_threads(1)
        .build()
        .unwrap();
    runtime.block_on(async {
        use std::os::unix::ffi::OsStrExt;
        let dir = subprocess::fifo_dir();
        let path = dir.path().join("pipe.pdf");
        let cpath = std::ffi::CString::new(path.as_os_str().as_bytes()).unwrap();
        // SAFETY: cpath is a live NUL-terminated path; mkfifo does not retain its pointer.
        assert_eq!(unsafe { libc::mkfifo(cpath.as_ptr(), 0o600) }, 0);
        let (sender, receiver) = std::sync::mpsc::channel();
        let writer = fifo_writer(path.clone(), receiver);
        let server = Server::new(vec![
            response(201, upload("up", "ns"), ""),
            response(200, job("job", URI, "ns"), ""),
        ]);
        let client = server.client();
        let (release, blocked) = std::sync::mpsc::channel();
        let (ready, entered) = std::sync::mpsc::channel();
        let blocker = tokio::task::spawn_blocking(move || {
            ready.send(()).unwrap();
            blocked.recv().unwrap();
        });
        entered.recv_timeout(Duration::from_secs(2)).unwrap();
        subprocess::setup_failure();
        if subprocess::fault() == "absent-reader" {
            drop(sender);
            drop(release);
            println!("FIFO reader absent");
            writer.join();
            panic!("FIFO writer completed without a reader");
        }
        let options = if subprocess::fault() == "early-error" {
            FileIngestOptions::default().expected_revision(-1)
        } else {
            FileIngestOptions::default().source_uri(URI)
        };
        let (result, ()) = tokio::join!(
            client.knowledge_start_file_ingest_with_options(&path, options),
            async {
                tokio::time::sleep(Duration::from_millis(10)).await;
                let _ = sender.send(());
                tokio::time::sleep(Duration::from_millis(100)).await;
                release.send(()).unwrap();
            }
        );
        blocker.await.unwrap();
        if subprocess::fault() == "early-error" {
            let failure = result.as_ref().unwrap_err();
            assert_failure(failure, "prepare", false, None);
            assert!(matches!(underlying(&failure.error), Error::Input(_)));
            no_request(&server).await;
            println!("FIFO preparation rejected");
            assert!(!writer.cancel_and_join());
            return;
        }
        let heartbeat = writer.join();
        result.unwrap();
        assert!(heartbeat, "file read blocked the runtime's heartbeat");
        assert_upload_request(&server.request().await, "ns", "pipe.pdf", "");
        server.request().await;
    });
}

#[test]
fn hashing_an_upload_uses_the_blocking_pool() {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .max_blocking_threads(1)
        .build()
        .unwrap();
    let server = Server::new(vec![response(201, upload("up", "ns"), "")]);
    let client = server.client();
    let (release, blocked) = std::sync::mpsc::channel();
    let (started, ready) = std::sync::mpsc::channel();
    let blocker = runtime.spawn_blocking(move || {
        started.send(()).unwrap();
        blocked.recv_timeout(Duration::from_secs(2)).unwrap();
    });
    ready.recv_timeout(Duration::from_secs(2)).unwrap();
    runtime.block_on(async {
        let uploading = client.knowledge_upload(BYTES.to_vec(), "notes.pdf");
        tokio::pin!(uploading);
        let early = tokio::select! {
            result = &mut uploading => Some(result),
            _ = tokio::time::sleep(Duration::from_millis(30)) => None,
        };
        release.send(()).unwrap();
        blocker.await.unwrap();
        assert!(
            early.is_none(),
            "upload did not queue hashing in the blocking pool"
        );
        assert_upload(&uploading.await.unwrap(), &upload("up", "ns"));
        assert_upload_request(&server.request().await, "ns", "notes.pdf", "");
    });
}
