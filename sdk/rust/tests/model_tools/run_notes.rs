use super::*;

// Search includes run notes only when the request names the run in its body.
fn note_server() -> Server {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    listener.set_nonblocking(true).unwrap();
    let (sender, requests) = mpsc::unbounded_channel();
    let stop = Arc::new(AtomicBool::new(false));
    let stopped = stop.clone();
    let worker = thread::spawn(move || {
        let mut notes = HashMap::<String, String>::new();
        while !stopped.load(Ordering::Relaxed) {
            let (mut stream, _) = match listener.accept() {
                Ok(pair) => pair,
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::park_timeout(Duration::from_millis(5));
                    continue;
                }
                Err(e) => panic!("accept: {e}"),
            };
            stream.set_nonblocking(false).unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            stream
                .set_write_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            let request = read_request(&mut stream);
            let scope = [
                "org",
                "namespace",
                "agent",
                "user_id",
                "session_id",
                "run_id",
            ]
            .map(|key| request.body[key].as_str().unwrap_or("-").to_owned())
            .join("/");
            let data = if request.line.contains("/run.begin ") {
                json!({"run_id":"current","started_at":"2026-01-01T00:00:00Z"})
            } else if request.line.contains("/run.complete ") {
                json!({"run_id":"current","status":"completed","duration_ms":1})
            } else if request.line.contains("/working_memory.append ") {
                notes
                    .entry(scope)
                    .or_default()
                    .push_str(request.body["addition"].as_str().unwrap());
                note_receipt()
            } else if request.line.contains("/memory.search ") {
                let (content, run_note) = if request.body["run_id"] == "current" {
                    ("current-run fact", notes.get(&scope))
                } else {
                    ("prior-run fact", None)
                };
                let scratchpad = match run_note {
                    Some(note) => format!("## scratchpad\n{note}\n\n## session\nsession note"),
                    None => "## session\nsession note".to_owned(),
                };
                json!({"results":[{"memory_key":"fact","memory_type":"semantic","distance":0.0,"content_excerpt":content,"similarity":1.0}],
                    "embedding_model":"test","scratchpad":scratchpad,"scratchpad_blocks":1 + usize::from(run_note.is_some())})
            } else if request.line.contains("/memory.ask ") {
                let content = notes.get(&scope).cloned().unwrap_or_default();
                json!({"answer":content,"abstain":content.is_empty(),"memory_keys":[]})
            } else {
                assert!(request.line.contains("/working_memory.render "));
                let content = notes.get(&scope).cloned().unwrap_or_default();
                render_receipt(&content)
            };
            sender.send(request).unwrap();
            stream
                .write_all(response(200, data, "").as_bytes())
                .unwrap();
        }
    });
    Server {
        url,
        requests: Mutex::new(requests),
        stop,
        worker: Some(worker),
    }
}

pub(super) fn render_receipt(content: &str) -> Value {
    json!({"rendered":content,"blocks":[],"block_count":usize::from(!content.is_empty()),
        "total_chars":content.chars().count()})
}

async fn assert_requests(server: &Server, explicit_run: bool) {
    let note = server.request().await;
    let search = server.request().await;
    assert!(search.line.contains("/memory.search "));
    if explicit_run {
        assert_eq!(search.body["run_id"], "current");
        assert!(server.requests.lock().await.try_recv().is_err());
        return;
    }
    assert!(search.body.get("run_id").is_none());
    assert_eq!(search.headers["x-loom-run-id"], "current");
    let render = server.request().await;
    assert!(render.line.contains("/working_memory.render "));
    assert_eq!(render.body["format"], "markdown");
    for key in [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "run_id",
    ] {
        assert_eq!(render.body[key], note.body[key], "{key}");
    }
    assert_eq!(render.body["run_id"], "current");
}

fn assert_recall(text: &str, content: &str, explicit_run: bool) {
    let out: Value = serde_json::from_str(text).unwrap();
    if explicit_run {
        assert_eq!(
            out["scratchpad"],
            "## scratchpad\n本轮计划\n\n## session\nsession note"
        );
        assert_eq!(out["scratchpad_blocks"], 2);
        assert!(out.get("run_scratchpad").is_none());
    } else {
        assert_eq!(out["scratchpad"], "## session\nsession note");
        assert_eq!(out["scratchpad_blocks"], 1);
        assert_eq!(out["run_scratchpad"], "本轮计划");
        assert_eq!(out["run_scratchpad_blocks"], 1);
    }
    assert_eq!(out["memories"][0]["content"], content);
}

#[tokio::test]
async fn explicit_run_recall_filters_memories_and_reads_written_notes() {
    let server = note_server();
    let tools = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .user_id("user")
        .session_id("session")
        .run_id("current")
        .build()
        .unwrap()
        .tools();
    tools
        .execute("loom_note", &json!({"addition":"本轮计划"}))
        .await
        .unwrap();
    assert_recall(
        &tools
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap(),
        "current-run fact",
        true,
    );
    assert_requests(&server, true).await;
}

#[tokio::test]
async fn run_handle_recall_reads_written_notes() {
    let server = note_server();
    let mut run = server.client().start_run("task").await.unwrap();
    server.request().await;
    let tools = run.client().tools();
    tools
        .execute("loom_note", &json!({"addition":"本轮计划"}))
        .await
        .unwrap();
    assert_recall(
        &tools
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap(),
        "prior-run fact",
        false,
    );
    assert_requests(&server, false).await;
    run.complete("done").await.unwrap();
    server.request().await;
    assert!(tools
        .execute("loom_recall", &json!({"query":"q"}))
        .await
        .is_err());
    assert!(server.requests.lock().await.try_recv().is_err());
}

#[tokio::test]
async fn recall_keeps_run_admission_until_notes_arrive() {
    let (server, release) = Server::with_response_gate(
        vec![
            response(
                200,
                json!({"run_id":"current","started_at":"2026-01-01T00:00:00Z"}),
                "",
            ),
            response(200, json!({"results":[],"embedding_model":"test"}), ""),
            response(200, render_receipt("note"), ""),
            response(
                200,
                json!({"run_id":"current","status":"completed","duration_ms":1}),
                "",
            ),
        ],
        2,
    );
    let mut run = server.client().start_run("task").await.unwrap();
    server.request().await;
    let tools = run.client().tools();
    let pending =
        tokio::spawn(async move { tools.execute("loom_recall", &json!({"query":"q"})).await });
    server.request().await;
    assert!(server
        .request()
        .await
        .line
        .contains("/working_memory.render "));
    assert!(run.complete("too early").await.is_err());
    release.send(()).unwrap();
    let out: Value = serde_json::from_str(&pending.await.unwrap().unwrap()).unwrap();
    assert_eq!(out["run_scratchpad"], "note");
    run.complete("done").await.unwrap();
    server.request().await;
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_recall_reads_written_run_notes() {
    let server = note_server();
    let tools = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .user_id("user")
        .session_id("session")
        .run_id("current")
        .build()
        .unwrap()
        .tools();
    tools
        .execute("loom_note", &json!({"addition":"本轮计划"}))
        .unwrap();
    assert_recall(
        &tools.execute("loom_recall", &json!({"query":"q"})).unwrap(),
        "current-run fact",
        true,
    );
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
        .block_on(assert_requests(&server, true));
}

#[tokio::test]
async fn explicit_run_ask_reads_written_notes() {
    let server = note_server();
    let tools = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .run_id("current")
        .build()
        .unwrap()
        .tools();
    tools
        .execute("loom_note", &json!({"addition":"本轮计划"}))
        .await
        .unwrap();
    let out: Value = serde_json::from_str(
        &tools
            .execute("loom_ask", &json!({"query":"plan?"}))
            .await
            .unwrap(),
    )
    .unwrap();
    assert_eq!(out["answer"], "本轮计划");
    let note = server.request().await;
    let ask = server.request().await;
    assert!(ask.line.contains("/memory.ask "));
    assert_eq!(ask.body["run_id"], note.body["run_id"]);
    assert_eq!(ask.body["run_id"], "current");
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_explicit_run_ask_reads_written_notes() {
    let server = note_server();
    let tools = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .run_id("current")
        .build()
        .unwrap()
        .tools();
    tools
        .execute("loom_note", &json!({"addition":"本轮计划"}))
        .unwrap();
    let out: Value = serde_json::from_str(
        &tools
            .execute("loom_ask", &json!({"query":"plan?"}))
            .unwrap(),
    )
    .unwrap();
    assert_eq!(out["answer"], "本轮计划");
}

#[tokio::test]
async fn ambient_run_ask_keeps_notes_out_of_the_reader_scope() {
    let server = note_server();
    let mut run = server.client().start_run("task").await.unwrap();
    server.request().await;
    let tools = run.client().tools();
    tools
        .execute("loom_note", &json!({"addition":"本轮计划"}))
        .await
        .unwrap();
    let out: Value = serde_json::from_str(
        &tools
            .execute("loom_ask", &json!({"query":"plan?"}))
            .await
            .unwrap(),
    )
    .unwrap();
    assert_eq!(out["answer"], "");
    assert_eq!(out["abstain"], true);
    server.request().await;
    let ask = server.request().await;
    assert!(ask.body.get("run_id").is_none());
    assert_eq!(ask.headers["x-loom-run-id"], "current");
    run.complete("done").await.unwrap();
    server.request().await;
}

#[tokio::test]
async fn unnamed_runs_do_not_filter_readers() {
    for run_id in ["", "-"] {
        let server = Server::new(vec![
            response(200, json!({"results":[],"embedding_model":"test"}), ""),
            response(
                200,
                json!({"answer":"","abstain":true,"memory_keys":[]}),
                "",
            ),
        ]);
        let tools = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("")
            .run_id(run_id)
            .build()
            .unwrap()
            .tools();
        for name in ["loom_recall", "loom_ask"] {
            tools.execute(name, &json!({"query":"q"})).await.unwrap();
            assert!(server.request().await.body.get("run_id").is_none());
        }
        assert!(server.requests.lock().await.try_recv().is_err());
    }
}

#[tokio::test]
async fn run_notes_obey_the_result_budget_and_preserve_empty_receipts() {
    for content in ["".to_owned(), "计划".repeat(1000)] {
        let server = Server::new(vec![response(
            200,
            json!({"results":[],"embedding_model":"test",
                "scratchpad":content,"scratchpad_blocks":usize::from(!content.is_empty())}),
            "",
        )]);
        let tools = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("")
            .run_id("current")
            .build()
            .unwrap()
            .tools()
            .max_result_chars(300)
            .unwrap();
        let text = tools
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap();
        assert!(text.chars().count() <= 300);
        let out: Value = serde_json::from_str(&text).unwrap();
        if content.is_empty() {
            assert_eq!(out["scratchpad"], "");
            assert_eq!(out["scratchpad_blocks"], 0);
        } else {
            assert_eq!(out["insufficient"], true);
            assert_eq!(out["metadata_omitted"], true);
        }
        server.request().await;
        assert!(server.requests.lock().await.try_recv().is_err());
    }
}

#[tokio::test]
async fn explicit_run_recall_returns_each_note_once_within_budget() {
    let note = "x".repeat(500);
    let run_note = format!("## run\n{note}");
    for session_note in ["", "\n\n## session\nDistinct session note"] {
        let scratchpad = format!("{run_note}{session_note}");
        let block_count = 1 + usize::from(!session_note.is_empty());
        let server = Server::new(vec![
            response(
                200,
                json!({"results":[],"embedding_model":"test",
                    "scratchpad":scratchpad,"scratchpad_blocks":block_count}),
                "",
            ),
            response(200, render_receipt(&run_note), ""),
        ]);
        let tools = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("")
            .session_id("session")
            .run_id("current")
            .build()
            .unwrap()
            .tools()
            .max_result_chars(800)
            .unwrap();
        let text = tools
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap();
        let out: Value = serde_json::from_str(&text).unwrap();
        assert_ne!(out["insufficient"], true, "{text}");
        assert!(text.chars().count() <= 800);
        assert_eq!(out["scratchpad"], scratchpad);
        assert_eq!(out["scratchpad_blocks"], block_count);
        assert_eq!(text.matches(&note).count(), 1);
        assert!(out.get("run_scratchpad").is_none());
        let search = server.request().await;
        assert!(search.line.contains("/memory.search "));
        assert_eq!(search.body["run_id"], "current");
        assert_eq!(search.body["session_id"], "session");
        assert!(server.requests.lock().await.try_recv().is_err());
    }
}

#[tokio::test]
async fn ambient_run_note_read_failures_are_not_silently_omitted() {
    for (status, data) in [
        (200, json!({"rendered":false})),
        (403, json!({"detail":"denied"})),
    ] {
        let server = Server::new(vec![
            response(
                200,
                json!({"run_id":"current","started_at":"2026-01-01T00:00:00Z"}),
                "",
            ),
            response(200, json!({"results":[],"embedding_model":"test"}), ""),
            response(status, data, ""),
        ]);
        let run = server.client().start_run("task").await.unwrap();
        server.request().await;
        let tools = run.client().tools();
        let error = tools
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap_err();
        if status == 200 {
            assert!(matches!(error, Error::Protocol { .. }));
        } else {
            assert!(matches!(error, Error::Api(api) if api.status == 403));
        }
        server.request().await;
        server.request().await;
        assert!(server.requests.lock().await.try_recv().is_err());
    }
}
