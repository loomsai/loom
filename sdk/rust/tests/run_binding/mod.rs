use super::*;
use clickhouse_loom::{CallOptions, RouteRequest, RunBeginInput, RunFinishError, RunState};

fn begin(id: &str) -> String {
    response(
        200,
        json!({"run_id":id,"started_at":"2026-01-01T00:00:00Z"}),
        "",
    )
}

fn complete(id: &str) -> String {
    response(
        200,
        json!({"run_id":id,"status":"completed","duration_ms":1}),
        "",
    )
}

#[tokio::test]
async fn explicit_begin_scope_survives_blank_base_identity_into_write_and_finish() {
    let server = Server::new(vec![begin("a"), response(200, "{}", ""), complete("a")]);
    let root = Client::builder("", "", "bot")
        .base_url(&server.url)
        .api_key("")
        .build()
        .unwrap();
    let mut run = root
        .start_run_with_options(
            RunBeginInput::new("task")
                .org("selected-org")
                .namespace("selected-ns"),
            CallOptions::default(),
        )
        .await
        .unwrap();
    let sent = server.request().await;
    assert_eq!(sent.body["org"], "selected-org");
    assert_eq!(sent.body["namespace"], "selected-ns");
    run.client()
        .call::<Value>(
            "memory.set",
            &json!({"value":"text"}),
            CallOptions::default(),
        )
        .await
        .unwrap();
    let write = server.request().await;
    assert_eq!(write.body["org"], "selected-org");
    assert_eq!(write.body["namespace"], "selected-ns");
    run.complete("done").await.unwrap();
    let ended = server.request().await;
    assert_eq!(ended.body["org"], "selected-org");
    assert_eq!(ended.body["namespace"], "selected-ns");
}

#[tokio::test]
async fn nested_begin_counts_as_parent_work_and_terminal_clones_cannot_start_runs() {
    let (server, release) =
        Server::with_response_gate(vec![begin("a"), begin("b"), complete("a")], 1);
    let mut parent = server.client().start_run("parent").await.unwrap();
    server.request().await;
    let bound = parent.client().clone();
    let pending = tokio::spawn(async move { bound.start_run("child").await });
    server.request().await;
    assert!(matches!(
        parent.complete("too early").await,
        Err(RunFinishError::Busy { in_flight: 1 })
    ));
    assert_eq!(parent.state(), RunState::Active);
    release.send(()).unwrap();
    let child = pending.await.unwrap().unwrap();
    drop(child);
    let bound = parent.client().clone();
    parent.complete("done").await.unwrap();
    assert!(bound.start_run("after close").await.is_err());
    let empty = Server::new(vec![begin("abandoned")]);
    let owner = empty.client().start_run("task").await.unwrap();
    let clone = owner.client().clone();
    drop(owner);
    assert!(clone.start_run("after drop").await.is_err());
}

#[tokio::test]
async fn warm_permissions_and_early_can_call_obey_terminal_admission() {
    let server = Server::new(vec![
        begin("a"),
        response(
            200,
            json!({"build_commit":"base","schema_version":"1","ops":[]}),
            "",
        ),
        complete("a"),
    ]);
    let mut run = server.client().start_run("task").await.unwrap();
    run.client()
        .permissions(Duration::from_secs(60))
        .await
        .unwrap();
    let bound = run.client().clone();
    run.complete("done").await.unwrap();
    assert!(bound.permissions(Duration::from_secs(60)).await.is_err());
    assert!(bound.can_call("unknown.op").await.is_err());
}

#[tokio::test]
async fn binding_defaults_only_declared_missing_fields_and_preserves_explicit_filters() {
    let operations = [
        ("memory.search", json!({}), None),
        ("memory.search_trace", json!({}), None),
        ("memory.ask", json!({}), None),
        ("memory.list", json!({}), None),
        ("memory.set", json!({"value":"text"}), Some(json!("run-a"))),
        ("context.pack", json!({}), Some(json!("run-a"))),
        ("working_memory.get", json!({}), Some(json!("run-a"))),
        ("run.get", json!({"run_id":"target"}), Some(json!("target"))),
        ("new.unknown", json!({}), None),
        (
            "memory.search",
            json!({"run_id":"run-a"}),
            Some(json!("run-a")),
        ),
        (
            "memory.set",
            json!({"value":"text","run_id":null}),
            Some(Value::Null),
        ),
        (
            "memory.set",
            json!({"value":"text","run_id":""}),
            Some(json!("")),
        ),
        (
            "memory.set",
            json!({"value":"text","run_id":"-"}),
            Some(json!("-")),
        ),
        (
            "memory.set",
            json!({"value":"text","run_id":"other"}),
            Some(json!("other")),
        ),
    ];
    let mut responses = vec![begin("run-a")];
    responses.extend(operations.iter().map(|_| response(200, "{}", "")));
    responses.push(complete("run-a"));
    let server = Server::new(responses);
    let root = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .run_id("legacy")
        .user_id("old-user")
        .session_id("old-session")
        .build()
        .unwrap();
    let mut run = root
        .start_run_with_options(
            RunBeginInput::new("task")
                .user_id("new-user")
                .session_id("new-session"),
            CallOptions::default(),
        )
        .await
        .unwrap();
    let started = server.request().await;
    assert_eq!(started.body["user_id"], "new-user");
    assert_eq!(started.body["session_id"], "new-session");
    assert!(!started.headers.contains_key("x-loom-run-id"));
    for (op, body, expected) in operations {
        run.client()
            .call::<Value>(op, &body, CallOptions::default())
            .await
            .unwrap();
        let sent = server.request().await;
        assert_eq!(sent.headers["x-loom-run-id"], "run-a", "{op}");
        assert_eq!(sent.body.get("run_id").cloned(), expected, "{op}");
        if op == "memory.set" {
            assert_eq!(sent.body["user_id"], "new-user");
            assert_eq!(sent.body["session_id"], "new-session");
        }
    }
    run.complete("done").await.unwrap();
    let ended = server.request().await;
    assert!(!ended.headers.contains_key("x-loom-run-id"));
    assert_eq!(ended.body["user_id"], "new-user");
    assert_eq!(ended.body["session_id"], "new-session");
}

#[tokio::test]
async fn two_handles_and_root_share_transport_without_sharing_labels() {
    let server = Server::new(vec![
        begin("a"),
        begin("b"),
        response(200, "{}", ""),
        response(200, "{}", ""),
        response(200, "{}", ""),
        complete("a"),
        complete("b"),
    ]);
    let root = server.client();
    let mut a = root.start_run("first task").await.unwrap();
    let mut b = root.start_run("second task").await.unwrap();
    server.request().await;
    server.request().await;
    for (client, label) in [
        (a.client().clone(), Some("a")),
        (b.client().clone(), Some("b")),
        (root, None),
    ] {
        client
            .call::<Value>("ops.health", &json!({}), CallOptions::default())
            .await
            .unwrap();
        assert_eq!(
            server
                .request()
                .await
                .headers
                .get("x-loom-run-id")
                .map(String::as_str),
            label
        );
    }
    a.complete("done").await.unwrap();
    b.complete("done").await.unwrap();
}

#[tokio::test]
async fn route_body_stays_opaque_and_raw_ask_needs_manual_credit() {
    let server = Server::new(vec![
        begin("a"),
        response(
            200,
            json!({"abstain":false,"source":"record","memory_keys":["raw-key"]}),
            "",
        ),
        complete("a"),
    ]);
    let mut run = server.client().start_run("task").await.unwrap();
    server.request().await;
    let raw: Value = run
        .client()
        .request_json(
            RouteRequest::post("/v1/memory.ask").json(&json!({"question":"q","run_id":null})),
        )
        .await
        .unwrap();
    assert_eq!(raw["source"], "record");
    let sent = server.request().await;
    assert_eq!(sent.headers["x-loom-run-id"], "a");
    assert_eq!(sent.body, json!({"question":"q","run_id":null}));
    run.complete("done").await.unwrap();
    assert_eq!(server.request().await.body["memories_used"], json!([]));
}

#[tokio::test]
async fn slow_route_body_keeps_run_busy_until_call_is_cancelled() {
    let server = Server::new(vec![begin("a"), "hold-body".into(), complete("a")]);
    let mut run = server.client().start_run("task").await.unwrap();
    server.request().await;
    let bound = run.client().clone();
    let pending = tokio::spawn(async move { bound.request(RouteRequest::get("/v1/whoami")).await });
    server.request().await;
    assert!(run.complete("too early").await.is_err());
    assert_eq!(run.state(), RunState::Active);
    pending.abort();
    assert!(pending.await.unwrap_err().is_cancelled());
    run.complete("done").await.unwrap();
}

#[tokio::test]
async fn assistant_permit_releases_at_answer_without_another_next() {
    let body = format!(
        "data: {}\n\ndata: [DONE]\n\n",
        json!({"object":"chat.completion.chunk","id":"assistant-own",
            "choices":[{"delta":{"content":"answer"}}]})
    );
    let server = Server::new(vec![
        begin("a"),
        format!(
            "delayed:{}",
            response(200, body, "Content-Type: text/event-stream\r\n")
        ),
        complete("a"),
    ]);
    let mut run = server.client().start_run("task").await.unwrap();
    server.request().await;
    let mut stream = run.client().assistant().stream("question").await.unwrap();
    assert_eq!(server.request().await.headers["x-loom-run-id"], "a");
    assert!(run.complete("too early").await.is_err());
    while let Some(event) = stream.next().await {
        if let clickhouse_loom::AssistantEvent::Answer(answer) = event.unwrap() {
            assert_eq!(answer.run_id, "assistant-own");
            break;
        }
    }
    run.complete("done").await.unwrap();
    assert_eq!(server.request().await.body["memories_used"], json!([]));
}

#[tokio::test]
async fn cancelling_pending_assistant_next_keeps_admission_until_stream_drop() {
    let server = Server::new(vec![begin("a"), "hold-sse".into(), complete("a")]);
    let mut run = server.client().start_run("task").await.unwrap();
    server.request().await;
    let mut stream = run.client().assistant().stream("question").await.unwrap();
    server.request().await;
    {
        let mut next = std::pin::pin!(stream.next());
        let polled = std::future::poll_fn(|cx| {
            std::task::Poll::Ready(std::future::Future::poll(next.as_mut(), cx))
        })
        .await;
        assert!(polled.is_pending());
    }
    assert!(run.complete("too early").await.is_err());
    assert_eq!(run.state(), RunState::Active);
    drop(stream);
    run.complete("done").await.unwrap();
}

#[cfg(unix)]
async fn fifo_writer(path: &std::path::Path) -> std::fs::File {
    use std::os::unix::fs::OpenOptionsExt;
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        match std::fs::OpenOptions::new()
            .write(true)
            .custom_flags(libc::O_NONBLOCK)
            .open(path)
        {
            Ok(writer) => return writer,
            Err(error)
                if error.raw_os_error() == Some(libc::ENXIO) && Instant::now() < deadline =>
            {
                tokio::task::yield_now().await;
            }
            Err(error) => panic!("pipe reader did not start: {error}"),
        }
    }
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn owner_drop_preserves_admitted_file_ingest_through_upload_submit_and_wait() {
    for wait in [false, true] {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("input.txt");
        let name = std::ffi::CString::new(path.to_str().unwrap()).unwrap();
        assert_eq!(unsafe { libc::mkfifo(name.as_ptr(), 0o600) }, 0);
        let mut replies = vec![
            begin("a"),
            response(
                200,
                json!({
                    "upload_id":"upload", "namespace":"ns", "sha256":"digest", "size":10,
                    "filename":"input.txt", "format":"text", "expires_at":"expiry"
                }),
                "",
            ),
            response(
                200,
                json!({
                    "ingestion_id":"job", "state":"pending", "source_uri":"file:test", "namespace":"ns"
                }),
                "",
            ),
        ];
        if wait {
            replies.push(response(
                200,
                json!({
                    "found":true, "ingestion_id":"job", "state":"ready"
                }),
                "",
            ));
        }
        let server = Server::new(replies);
        let run = server.client().start_run("read file").await.unwrap();
        server.request().await;
        let bound = run.client().clone();
        let abandoned = bound.clone();
        let read_path = path.clone();
        let task = tokio::spawn(async move {
            if wait {
                let status = bound.knowledge_ingest_file(read_path).await?;
                assert_eq!(status.state, "ready");
                Ok(status.ingestion_id)
            } else {
                bound
                    .knowledge_start_file_ingest(read_path)
                    .await
                    .map(|job| job.ingestion_id)
            }
        });
        let mut writer = fifo_writer(&path).await;
        drop(run);
        assert!(matches!(
            abandoned
                .call::<Value>("ops.health", &json!({}), CallOptions::default())
                .await
                .unwrap_err()
                .error,
            Error::Input(_)
        ));
        writer.write_all(b"task input").unwrap();
        drop(writer);
        assert_eq!(task.await.unwrap().unwrap(), "job");
        let uploaded = server.request().await;
        assert!(uploaded.line.starts_with("POST /v1/knowledge.upload?"));
        assert_eq!(uploaded.headers["x-loom-run-id"], "a");
        let submitted = server.request().await;
        assert!(submitted.line.starts_with("POST /v1/knowledge.ingest "));
        assert_eq!(submitted.body["upload_id"], "upload");
        assert_eq!(submitted.headers["x-loom-run-id"], "a");
        if wait {
            let polled = server.request().await;
            assert!(polled.line.starts_with("POST /v1/knowledge.ingest_status "));
            assert_eq!(polled.headers["x-loom-run-id"], "a");
        }
    }
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cancelled_file_future_remains_busy_until_uncancellable_reader_exits() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("input.txt");
    let name = std::ffi::CString::new(path.to_str().unwrap()).unwrap();
    // A pipe makes the real spawn_blocking file read wait for an explicit release.
    assert_eq!(unsafe { libc::mkfifo(name.as_ptr(), 0o600) }, 0);
    let server = Server::new(vec![begin("a"), complete("a")]);
    let mut run = server.client().start_run("read file").await.unwrap();
    server.request().await;
    let bound = run.client().clone();
    let read_path = path.clone();
    let task = tokio::spawn(async move { bound.knowledge_start_file_ingest(read_path).await });
    let mut writer = fifo_writer(&path).await;
    task.abort();
    assert!(task.await.unwrap_err().is_cancelled());
    assert!(run.complete("too early").await.is_err());
    assert_eq!(run.state(), RunState::Active);
    writer.write_all(b"task input").unwrap();
    drop(writer);
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        match run.complete("done").await {
            Ok(_) => break,
            Err(clickhouse_loom::RunFinishError::Busy { .. }) if Instant::now() < deadline => {
                tokio::task::yield_now().await;
            }
            Err(error) => panic!("reader lease did not release: {error}"),
        }
    }
    assert!(server.request().await.line.contains("run.complete"));
}
